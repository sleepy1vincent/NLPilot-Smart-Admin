import {
  Component, ChangeDetectorRef, ElementRef, HostListener, OnDestroy, OnInit, ViewChild, inject,
} from '@angular/core';
import { FormsModule } from '@angular/forms';
import { Subscription } from 'rxjs';
import { ApiService } from '../../services/api.service';
import { Product } from '../../models/product.model';
import { VoiceService } from '../../services/voice.service';

/** 对话区只放"话"：用户输入 + AI 的回复 / 模板话术 */
interface ChatMessage {
  role: 'user' | 'ai';
  content: string;
  /** 模板话术（clarify / refuse / 兜底）：虚线灰底 */
  system?: boolean;
  /** 多步总结 */
  summary?: boolean;
}

/** 右侧日志：AI 干了什么 */
interface LogEntry {
  time: string;
  level: 'INFO' | 'WARN' | 'ERROR';
  text: string;
  /** 可展开的原始数据 */
  detail?: string;
}

interface SysLog {
  seq: number;
  ts: string;
  level: 'INFO' | 'WARN' | 'ERROR';
  src: string;
  text: string;
}

interface ConvItem {
  id: number;
  title: string;
  count: number;
  last_update: string;
}

@Component({
  selector: 'app-chat',
  standalone: true,
  imports: [FormsModule],
  templateUrl: './chat.html',
  styleUrl: './chat.css',
})
export class Chat implements OnInit, OnDestroy {
  messages: ChatMessage[] = [];
  logs: LogEntry[] = [];
  conversations: ConvItem[] = [];
  conversationId: number | null = null;
  userInput = '';
  loading = false;
  now = '';
  showConvs = false;

  // 左侧控制台
  products: Product[] = [];
  productTotal = 0;
  timing: any = null;
  stats = { total: 0, stock: 0, low: 0, categories: 0 };
  private hot = new Set<string>();
  private hotTimer: any;

  // 本轮请求：用于「停止」
  private chatSub?: Subscription;
  private abort?: AbortController;
  private reqId = '';
  expanded = new Set<number>();

  // 系统日志（后端 print 流）
  sysLogs: SysLog[] = [];
  logOpen = false;
  logPaused = false;
  private logSrc?: EventSource;
  private logPending: SysLog[] = [];
  private logLastSeq = 0;

  @ViewChild('scroller') scroller?: ElementRef<HTMLElement>;

  private api = inject(ApiService);
  private cdr = inject(ChangeDetectorRef);
  readonly voice = inject(VoiceService);

  // 语音输入状态
  asrReady = false;
  micBusy = false;
  micSeconds = 0;
  micError = '';
  private micTimer: any;
  private timer: any;

  ngOnInit(): void {
    this.refreshConversations();
    this.loadProducts();
    this._checkAsr();
    this._initSyslog();
    this._tick();
    this.timer = setInterval(() => this._tick(), 1000);
  }

  ngOnDestroy(): void {
    if (this.timer) clearInterval(this.timer);
    if (this.hotTimer) clearTimeout(this.hotTimer);
    if (this.micTimer) clearInterval(this.micTimer);
    this.voice.cancel();
    this.logSrc?.close();
  }

  private _tick(): void {
    const d = new Date();
    const p = (n: number) => String(n).padStart(2, '0');
    this.now = `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} `
             + `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
    this.cdr.detectChanges();
  }

  // ---------------------------------------------------------------- 语音

  private _checkAsr(): void {
    this.api.asrHealth().subscribe({
      next: (res) => {
        this.asrReady = !!res?.data?.ready;
        this.cdr.detectChanges();
      },
      error: () => { this.asrReady = false; },
    });
  }

  /** 点一下开始录，再点一下结束并上送识别 */
  async toggleMic(): Promise<void> {
    if (this.loading || this.micBusy) return;

    if (this.voice.recording()) {
      await this._finishMic();
      return;
    }
    if (!this.asrReady) {
      this.micError = '语音识别未就绪：后端没装 faster-whisper 或未启动';
      this.cdr.detectChanges();
      return;
    }

    try {
      await this.voice.start();
      this.micError = '';
      this.micSeconds = 0;
      this._log('INFO', '开始录音…');
      this.micTimer = setInterval(() => {
        this.micSeconds += 1;
        if (this.micSeconds >= 30) this._finishMic();
        this.cdr.detectChanges();
      }, 1000);
      this.cdr.detectChanges();
    } catch (err: any) {
      this.micError = this._micErrText(err);
      this.cdr.detectChanges();
    }
  }

  /** 独立「停止」按钮：停止并送识别 */
  stopMic(): void {
    if (!this.voice.recording() || this.micBusy) return;
    this._finishMic();
  }

  /** Esc：直接丢弃这一段录音 */
  @HostListener('document:keydown', ['$event'])
  onDocKey(e: KeyboardEvent): void {
    if (e.key === 'Escape' && this.voice.recording()) {
      this.cancelMic();
      this._log('INFO', '已取消录音');
    }
  }

  cancelMic(): void {
    if (this.micTimer) clearInterval(this.micTimer);
    this.micTimer = undefined;
    this.voice.cancel();
    this.micSeconds = 0;
    this.cdr.detectChanges();
  }

  private async _finishMic(): Promise<void> {
    if (this.micTimer) clearInterval(this.micTimer);
    this.micTimer = undefined;
    const seconds = this.micSeconds;
    let blob: Blob | null = null;
    try {
      blob = await this.voice.stop();
    } catch (err: any) {
      this.micSeconds = 0;
      this.micError = '停止录音失败：' + (err?.message || err);
      this.cdr.detectChanges();
      return;
    }
    this.micSeconds = 0;
    this._log('INFO', '录音结束（' + seconds + 's），准备识别…');
    if (!blob) {
      this.micError = '没有录到声音，已取消';
      this.cdr.detectChanges();
      return;
    }
    if (seconds < 1) {
      this.micError = '录音太短（' + seconds + 's），已取消';
      this.cdr.detectChanges();
      return;
    }

    this.micBusy = true;
    this._log('INFO', '语音识别中…（' + seconds + 's）');
    this.cdr.detectChanges();

    this.api.transcribe(blob).subscribe({
      next: (res) => {
        const text = (res?.data?.text ?? '').trim();
        this.micBusy = false;
        if (text) {
          this.userInput = text;
          this._log('INFO', '语音转写：' + text + '（' + (res?.data?.ms ?? 0) + 'ms）');
        } else {
          this._log('WARN', '语音没听清，输入框未改动');
        }
        this.cdr.detectChanges();
      },
      error: (err) => {
        this.micBusy = false;
        this.micError = err?.error?.message || '语音识别失败';
        this._log('ERROR', '语音识别失败：' + this.micError);
        this.cdr.detectChanges();
      },
    });
  }

  private _micErrText(err: any): string {
    const name = err?.name || '';
    if (name === 'NotAllowedError') return '麦克风权限被拒绝，请在地址栏放开权限';
    if (name === 'NotFoundError') return '没有检测到麦克风设备';
    return '无法开始录音：' + (err?.message || name || '未知错误');
  }

  // ---------------------------------------------------------------- 控制台

  loadProducts(): void {
    this.api.getProducts().subscribe({
      next: (res) => {
        this.products = (res?.data?.items ?? []) as Product[];
        this.productTotal = res?.data?.total ?? 0;
        this._recalcStats();
        this.cdr.detectChanges();
      },
      error: () => {
        this.products = [];
        this._recalcStats();
      },
    });
  }

  private _recalcStats(): void {
    const ps = this.products;
    const cats = new Set(ps.map((p) => p.category).filter((c) => !!c));
    this.stats = {
      total: ps.length,
      stock: ps.reduce((s, p) => s + (Number(p.stock) || 0), 0),
      low: ps.filter((p) => (Number(p.stock) || 0) < 10).length,
      categories: cats.size,
    };
  }

  private _markHot(names: string[]): void {
    for (const n of names) this.hot.add(String(n).replace(/\s/g, ''));
    if (this.hotTimer) clearTimeout(this.hotTimer);
    this.hotTimer = setTimeout(() => {
      this.hot.clear();
      this.cdr.detectChanges();
    }, 5000);
  }

  isHot(name: string): boolean {
    return this.hot.has(String(name ?? '').replace(/\s/g, ''));
  }

  // ---------------------------------------------------------------- 会话

  refreshConversations(): void {
    this.api.listConversations().subscribe({
      next: (res) => {
        this.conversations = res?.data ?? [];
        this.cdr.detectChanges();
      },
      error: () => (this.conversations = []),
    });
  }

  toggleConvs(): void {
    this.showConvs = !this.showConvs;
    this.cdr.detectChanges();
  }

  newChat(): void {
    this.conversationId = null;
    this.messages = [];
    this.logs = [];
    this.timing = null;
    this.userInput = '';
    this.showConvs = false;
    this.cdr.detectChanges();
  }

  openChat(id: number): void {
    if (this.loading) return;
    this.api.getConversation(id).subscribe({
      next: (res) => {
        const rows = res?.data?.messages ?? [];
        this.conversationId = id;
        this.messages = rows.map((m: any) => ({
          role: m.role === 'user' ? 'user' : 'ai',
          content: m.content,
        }));
        // 历史日志：后端 action_logs 里存的每一步
        const rawLogs: any[] = res?.data?.logs ?? [];
        this.logs = rawLogs.map((a: any) => this._logFromRow(a)).reverse();
        if (!this.logs.length) {
          this.logs = [{
            time: this._hm(new Date()), level: 'INFO',
            text: `已载入历史会话 #${id}（${rows.length} 条消息，本次对话没有工具记录）`,
          }];
        }
        this.showConvs = false;
        this.cdr.detectChanges();
        this._scrollToEnd();
      },
    });
  }

  removeChat(ev: Event, id: number): void {
    ev.stopPropagation();
    if (!confirm('删除这个对话？')) return;
    this.api.deleteConversation(id).subscribe({
      next: () => {
        if (this.conversationId === id) this.newChat();
        this.refreshConversations();
      },
    });
  }

  // ---------------------------------------------------------------- 发送

  send(): void {
    const text = this.userInput.trim();
    if (!text || this.loading) return;

    this.messages.push({ role: 'user', content: text });
    this.userInput = '';
    this.loading = true;
    this.cdr.detectChanges();
    this._scrollToEnd();
    this._log('INFO', `收到指令：${text}`);

    this.reqId = (globalThis as any).crypto?.randomUUID?.()
      || `${Date.now()}-${Math.random().toString(16).slice(2)}`;
    this.abort = new AbortController();
    const ctrl = this.abort;
    this.api.streamChat(text, this.conversationId, this.reqId, {
      step: (e) => this._onStep(e),
      done: (p) => this._handleResponse({ data: p }, true),
      error: (m) => this._handleError({ error: { message: m } }),
    }, ctrl.signal)
      .catch((err) => {
        if (err?.name !== 'AbortError') {
          this._handleError({ error: { message: err?.message || '连接中断' } });
        }
      })
      .finally(() => {
        this.loading = false;
        this.cdr.detectChanges();
      });
  }

  /** 停止本轮：通知后端 + 断掉前端请求，已执行的步骤保留 */
  stop(): void {
    if (!this.loading) return;
    this._log('WARN', '用户点了停止，正在中断本轮…');
    if (this.reqId) {
      this.api.cancelChat(this.reqId).subscribe({ error: () => undefined });
    }
    this.abort?.abort();
    this.abort = undefined;
    this.chatSub?.unsubscribe();
    this.chatSub = undefined;
    this._pushAi('已停止本次操作（后面的步骤没有再执行）。', true);
  }

  onKey(e: KeyboardEvent): void {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      this.send();
    }
  }

  quick(text: string): void {
    this.userInput = text;
    this.send();
  }

  // ---------------------------------------------------------------- 响应

  private _handleResponse(res: any, stepsShown = false): void {
    this.chatSub = undefined;
    const data = res?.data ?? {};
    if (data.timing) this.timing = data.timing;
    const result = data.result ?? {};
    const isNew = this.conversationId === null;
    if (data.conversation_id) this.conversationId = data.conversation_id;

    // 1) 写操作需要确认
    if (result?.need_confirm) {
      this._log('WARN', `${result.action}(${this._args({ target: result.target })}) 等待人工确认`);
      const ok = confirm(result.message || '确认执行此操作？');
      if (ok) {
        this._doConfirm(result.action, result.target, result?.data ?? '');
      } else {
        this._pushAi('已取消', true);
        this._log('INFO', '用户取消，未执行');
      }
      if (isNew) this.refreshConversations();
      return;
    }

    // 2) 商品名没对上：反问
    if (result?.need_clarify) {
      this._pushAi(result.message || '你要找的是哪个商品？', true);
      this._log('WARN', `未匹配到商品：${result.message || ''}`);
      if (isNew) this.refreshConversations();
      return;
    }

    // 3) 真的执行了工具：动作全部进右侧日志，对话区只放话
    const steps: any[] = Array.isArray(data.steps) ? data.steps : [];
    for (const s of steps) {
      if (stepsShown) break;
      if (!s) continue;
      const call = `${s.tool}(${this._args(s.args)})`;
      if (s.skipped) {
        this._log('WARN', `${call} 被跳过：${s.skipped}`);
      } else if (s.ok) {
        this._log('INFO', `${call} → ${this._summarize(s.result)}`,
                  s.result ? JSON.stringify(s.result) : undefined);
      } else {
        this._log('ERROR', `${call} → 执行失败`);
      }
    }

    // 左栏：高亮被操作的商品，并刷新库存
    const touched = steps
      .map((s: any) => s?.args?.name ?? s?.result?.name)
      .filter((n: any) => typeof n === 'string' && n);
    if (touched.length) this._markHot(touched);
    if (steps.length) this.loadProducts();

    const summary = (data.reply || '').trim();
    if (summary) {
      this._pushAi(summary, false, true);
      this._log('INFO', `模型自述：${summary.slice(0, 40)}`);
    } else if (data.executed) {
      this._log('INFO', `执行完毕，共 ${data.executed} 步`);
    }
    if (isNew) this.refreshConversations();
  }

  private _doConfirm(action: string, target: string, data: any): void {
    this._log('INFO', `确认执行 ${action}(${this._args({ target, data })})`);
    this.api.confirm(action, target, data, this.conversationId).subscribe({
      next: (res: any) => {
        this._pushAi(res?.message || '操作成功', true);
        this._log('INFO', `确认完成：${res?.message || '操作成功'}`);
      },
      error: (err: any) => {
        const msg = err.error?.message || err.message;
        this._pushAi('操作失败：' + msg, true);
        this._log('ERROR', `确认失败：${msg}`);
      },
    });
  }

  private _handleError(err: any): void {
    let msg = '暂时无法处理，请稍后重试';
    if (err?.status === 0) msg = '网络连接失败，请检查后端是否启动（5001 端口）';
    else if (err?.status === 400) msg = err.error?.message || '输入格式不正确';
    else if (err?.status === 404) msg = '未找到相关数据';
    else if (err?.status >= 500) msg = '服务器暂时无法处理，请稍后重试';
    this._pushAi(msg, true);
    this._log('ERROR', `请求失败：${msg}`);
  }

  // ---------------------------------------------------------------- 渲染

  private _pushAi(content: string, system = false, summary = false): void {
    this.messages.push({ role: 'ai', content, system, summary });
    this.loading = false;
    this.cdr.detectChanges();
    this._scrollToEnd();
  }

  timingText(): string {
    const t = this.timing;
    if (!t) return '';
    const f = (ms: number) => (ms >= 1000 ? (ms / 1000).toFixed(2) + 's' : Math.round(ms) + 'ms');
    return '总 ' + f(t.total_ms || 0) + ' · LLM ' + f(t.llm_ms || 0) +
           ' · 工具 ' + f(t.tool_ms || 0) + ' · RAG ' + f(t.rag_ms || 0);
  }

  // -------------------------------- 系统日志

  toggleSyslog(): void {
    this.logOpen = !this.logOpen;
    if (this.logOpen) this._scrollSyslog();
    this.cdr.detectChanges();
  }

  clearSyslog(): void {
    this.sysLogs = [];
    this.logPending = [];
    this.cdr.detectChanges();
  }

  toggleSyslogPause(): void {
    this.logPaused = !this.logPaused;
    if (!this.logPaused && this.logPending.length) {
      this.sysLogs = [...this.sysLogs, ...this.logPending].slice(-500);
      this.logPending = [];
      this._scrollSyslog();
    }
    this.cdr.detectChanges();
  }

  private _initSyslog(): void {
    this.api.getLogs(0, 200).subscribe({
      next: (res) => {
        const items: SysLog[] = res?.data?.items ?? [];
        this.sysLogs = items.slice(-200);
        this.logLastSeq = res?.data?.last_seq ?? (items.length ? items[items.length - 1].seq : 0);
        this._connectSyslog();
      },
      error: () => this._connectSyslog(),
    });
  }

  private _connectSyslog(): void {
    if (this.logSrc) this.logSrc.close();
    try {
      const es = new EventSource('/api/logs/stream');
      es.addEventListener('log', (ev: MessageEvent) => {
        try {
          this._pushSyslog(JSON.parse(ev.data) as SysLog);
        } catch { /* 忽略半截事件 */ }
      });
      this.logSrc = es;
    } catch { /* 不支持 EventSource 时静默 */ }
  }

  private _pushSyslog(ev: SysLog): void {
    if (!ev || ev.seq <= this.logLastSeq) return;
    this.logLastSeq = ev.seq;
    if (this.logPaused) {
      this.logPending.push(ev);
      if (this.logPending.length > 500) this.logPending.shift();
      return;
    }
    this.sysLogs.push(ev);
    if (this.sysLogs.length > 500) this.sysLogs.shift();
    if (this.logOpen) this._scrollSyslog();
    this.cdr.detectChanges();
  }

  private _scrollSyslog(): void {
    setTimeout(() => {
      const el = document.querySelector('.syslog-body') as HTMLElement | null;
      if (el) el.scrollTop = el.scrollHeight;
    }, 0);
  }
  private _log(level: LogEntry['level'], text: string, detail?: string): void {
    this._logAt(this._hm(new Date()), level, text, detail);
  }

  private _logAt(time: string, level: LogEntry['level'], text: string, detail?: string): void {
    this.logs.unshift({ time, level, text, detail });
    if (this.logs.length > 300) this.logs.length = 300;
    this.cdr.detectChanges();
  }

  /** SSE 推来的一步：立刻上屏 */
  private _onStep(s: any): void {
    if (!s) return;
    const call = `${s.tool}(${this._args(s.args)})`;
    const at = s.at || this._hm(new Date());
    if (s.skipped) {
      this._logAt(at, 'WARN', `${call} 被跳过：${s.skipped}`);
    } else if (s.ok) {
      this._logAt(at, 'INFO', `${call} → ${this._summarize(s.result)}`,
        s.result ? JSON.stringify(s.result) : undefined);
    } else {
      this._logAt(at, 'ERROR', `${call} → 执行失败`);
    }
  }

  /** 把后端 action_logs 的一行还原成日志条目 */
  private _logFromRow(a: any): LogEntry {
    let args: any = a?.args;
    if (typeof args === 'string' && args) {
      try { args = JSON.parse(args); } catch { /* 保持原样 */ }
    }
    let detail: string | undefined = a?.detail || undefined;
    if (detail) {
      try { detail = JSON.stringify(JSON.parse(detail), null, 2); } catch { /* 保持原样 */ }
    }
    const call = `${a.tool}(${this._args(args)})`;
    const time = String(a.at || '').slice(11, 19) || this._hm(new Date());
    if (a.skipped) return { time, level: 'WARN', text: `${call} 被跳过：${a.skipped}` };
    if (a.ok === false) return { time, level: 'ERROR', text: `${call} → 执行失败` };
    return { time, level: 'INFO', text: `${call} → ${a.summary || 'ok'}`, detail };
  }

  private _hm(d: Date): string {
    const p = (n: number) => String(n).padStart(2, '0');
    return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  }

  private _args(args: any): string {
    if (!args || (typeof args === 'object' && !Object.keys(args).length)) return '';
    let s = JSON.stringify(args);
    if (s.length > 72) s = s.slice(0, 72) + '…';
    return s;
  }

  /** 把工具返回值压成一行摘要 */
  private _summarize(r: any): string {
    if (!r) return '无返回';
    const d = r.data;
    if (Array.isArray(d)) {
      if (!d.length) return r.message || '0 条';
      const names = d.slice(0, 3)
        .map((x: any) => x?.name || x?.product_name || '')
        .filter(Boolean);
      return `${d.length} 条` + (names.length ? `：${names.join('、')}` : '');
    }
    if (d && typeof d === 'object') {
      if ('id' in d) return `新增 id=${d.id}`;
      if ('affected' in d) return `影响 ${d.affected} 行`;
    }
    return r.message || 'ok';
  }

  toggleDetail(i: number): void {
    if (this.expanded.has(i)) this.expanded.delete(i);
    else this.expanded.add(i);
    this.cdr.detectChanges();
  }

  private _scrollToEnd(): void {
    setTimeout(() => {
      const el = this.scroller?.nativeElement;
      if (el) el.scrollTop = el.scrollHeight;
    }, 30);
  }
}
