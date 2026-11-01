import {App} from '@modelcontextprotocol/ext-apps';
const app = new App({name:'Jevdesk test app',version:'1.0.0'}, {}, {autoResize:false});
window.fixtureApp = app;
app.ontoolinput = input => { document.querySelector('#input-result').textContent = JSON.stringify(input.arguments); };
app.ontoolresult = result => { document.querySelector('#tool-result').textContent = JSON.stringify(result.structuredContent); };
app.onteardown = async () => ({});
const input = document.querySelector('#widget');
input.addEventListener('input', async () => { await app.updateModelContext({structuredContent:{chosen:input.value}}); document.querySelector('#context-result').textContent = 'Context saved'; });
document.querySelector('#forbidden').onclick = async () => {
  try { await app.callServerTool({name:'forbidden',arguments:{}}); } catch { document.querySelector('#denied').textContent = 'Unsupported'; }
};
app.connect().then(() => { document.querySelector('#connected').textContent = 'Official SDK connected'; });
