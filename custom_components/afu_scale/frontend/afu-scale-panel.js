/* 体脂秤个人曲线面板：把集成自带的 scale.html 作为 HA 原生侧边栏面板嵌入。
 * 由 afu_scale 集成在启动时自动注册，无需 configuration.yaml 配置。 */
const SCALE_FILE = '/afu_scale_static/scale.html';
const SCALE_VER = '1.5.1';

class AfuScalePanel extends HTMLElement {
  set hass(h) {
    this._hass = h;
    const t = AfuScalePanel.tokenOf(h);
    const u = AfuScalePanel.userOf(h);
    if (u) this._u = u;
    if (t && t !== this._tok) {
      this._tok = t;
      this._apply(t);
    } else if (this._loaded && u) {
      this._postAuth();
    }
  }
  get hass() { return this._hass; }

  static tokenOf(h) {
    try {
      const a = h && h.auth;
      return (a && a.data && a.data.access_token) || (a && a.accessToken) || '';
    } catch (e) { return ''; }
  }

  static userOf(h) {
    try {
      const u = h && h.user;
      if (!u || !u.id) return null;
      return { id: u.id, name: u.name || '' };
    } catch (e) { return null; }
  }

  _postAuth() {
    if (!this._frame || !this._frame.contentWindow) return;
    try {
      if (this._tok) {
        this._frame.contentWindow.postMessage({ type: 'ha-auth', token: this._tok }, location.origin);
      }
      if (this._u) {
        this._frame.contentWindow.postMessage(
          { type: 'ha-user', uid: this._u.id, uname: this._u.name }, location.origin);
      }
    } catch (e) {}
  }

  _apply(tok) {
    if (!this._frame) return;
    if (!this._loaded) { this._loaded = true; this._load(tok); }
    else { this._postAuth(); }
  }

  _load(tok) {
    this._verPromise.then((ver) => {
      let url = SCALE_FILE + '?v=' + encodeURIComponent(ver || SCALE_VER);
      if (tok) url += '&at=' + encodeURIComponent(tok);
      if (this._u) {
        url += '&uid=' + encodeURIComponent(this._u.id);
        if (this._u.name) url += '&uname=' + encodeURIComponent(this._u.name);
      }
      this._frame.src = url;
    });
  }

  connectedCallback() {
    if (this._ready) return;
    this._ready = true;
    this.style.cssText = 'display:block;width:100%;overflow:hidden';
    const frame = document.createElement('iframe');
    frame.setAttribute('title', '体脂秤');
    frame.setAttribute('allow', 'fullscreen');
    frame.style.cssText = 'display:block;width:100%;height:100%;border:0;background:#f3efe9';
    frame.addEventListener('load', () => this._postAuth());
    this._frame = frame;
    this.appendChild(frame);
    this._verPromise = fetch(SCALE_FILE, { method: 'HEAD', cache: 'no-store' })
      .then((r) => r.headers.get('etag') || '').catch(() => '');
    if (this._tok) { this._loaded = true; this._load(this._tok); }
    else { setTimeout(() => { if (this._loaded) return; this._loaded = true; this._load(''); }, 1500); }
    const fit = () => {
      let h = 0, n = this.parentElement;
      while (n) { const v = n.clientHeight; if (v > 200) { h = v; break; } n = n.parentElement; }
      if (!h) h = window.innerHeight;
      this.style.height = Math.round(h) + 'px';
    };
    this._fit = fit;
    fit();
    window.addEventListener('resize', fit);
    setTimeout(fit, 120); setTimeout(fit, 600); setTimeout(fit, 1600);
  }
  disconnectedCallback() { if (this._fit) window.removeEventListener('resize', this._fit); }
}
if (!customElements.get('afu-scale-panel')) {
  customElements.define('afu-scale-panel', AfuScalePanel);
}
