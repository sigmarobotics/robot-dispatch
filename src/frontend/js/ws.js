class WS {
  constructor() {
    this._handlers = {};
    this._ws = null;
    this._delay = 1000;
  }

  connect() {
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    this._ws = new WebSocket(`${proto}//${location.host}/ws`);
    this._ws.onmessage = (e) => {
      let msg;
      try { msg = JSON.parse(e.data); } catch { return; }
      (this._handlers[msg.event] || []).forEach((h) => {
        try { h(msg.data); } catch (err) { console.error(err); }
      });
    };
    this._ws.onclose = () => setTimeout(() => this.connect(), this._delay);
    this._ws.onerror = () => { try { this._ws.close(); } catch {} };
  }

  on(event, handler) {
    (this._handlers[event] = this._handlers[event] || []).push(handler);
  }
}

export const ws = new WS();
