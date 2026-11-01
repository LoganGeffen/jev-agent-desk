class McpAppHost {
  constructor(frame, version, options) {
    Object.assign(this, {frame, version, options});
  }
  async connect() {
    const {AppBridge, PostMessageTransport} = window.JevMcpSDK;
    const url = new URL(this.version.mcp_app.data_url, location.origin);
    if (url.origin !== location.origin || url.pathname !== '/api/visual/app' || url.searchParams.get('version') !== this.version.id) throw new Error('Invalid local app resource.');
    const response = await fetch(url, {signal:AbortSignal.timeout(8000)});
    if (!response.ok) throw new Error('App resource data unavailable.');
    const data = await response.json();
    if (!this.options.current()) return;
    if (data.resource?.uri !== this.version.mcp_app.resource?.uri || data.resource?.mimeType !== 'text/html;profile=mcp-app') throw new Error('App resource identity changed.');
    const bridge = this.bridge = new AppBridge(null, {name:'Jevdesk', version:'1.0.0'}, {}, {
      hostContext:{displayMode:'inline', availableDisplayModes:['inline'], theme:'light', platform:'web'},
    });
    bridge.oninitialized = async () => {
      if (!this.options.current()) return;
      await bridge.sendToolInput(data.tool_input);
      if (this.options.current()) await bridge.sendToolResult(data.tool_result);
    };
    bridge.onupdatemodelcontext = async params => {
      if (!this.options.current()) throw new Error('App version is no longer viewed.');
      const value = params.structuredContent ? JSON.stringify(params.structuredContent) : (params.content || []).filter(item => item.type === 'text').map(item => item.text).join('\n');
      if (!value?.trim() || value.length > 4000 || /[\u0000-\u0008\u000b\u000c\u000e-\u001f]/.test(value)) throw new Error('App context must contain 1–4000 characters.');
      this.options.saveContext(value);
      return {};
    };
    const denied = async () => { throw new Error('Unsupported in this local app host. Use the pane composer.'); };
    bridge.onmessage = denied; bridge.onopenlink = denied; bridge.oncalltool = denied; bridge.onreadresource = denied;
    bridge.onrequestdisplaymode = async () => ({mode:'inline'});
    bridge.onerror = () => {};
    const transport = new PostMessageTransport(this.frame.contentWindow, this.frame.contentWindow);
    await bridge.connect(transport);
    const receive = transport.onmessage;
    transport.onmessage = message => {
      if (this.options.current() && JSON.stringify(message).length <= 65536) receive?.(message);
    };
  }
  close() {
    const bridge = this.bridge; this.bridge = null;
    if (!bridge) return;
    bridge.teardownResource({reason:'View changed'}, {timeout:300}).catch(() => {}).finally(() => bridge.close());
  }
}
