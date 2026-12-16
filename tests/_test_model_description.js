/* 模型目录「备注」列：把 WorkBuddy 目录自带的模型说明显示在模型清单里。

   /v1/models 现在同时给 description_zh / description_en（原 description 保持不变）。
   面板在「名称」右侧加一列「备注」，同一格放中英两份，CSS 按界面语言只显示一份，
   切换语言不必重画表格；两句都没有时显示「—」。Run with Node.
*/
const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');

const html = dashboardHtml();
const script = dashboardScript();

let checks = 0;
const check = (label, cond, extra) => {
  checks += 1;
  assert.ok(cond, label + (extra ? '  [' + extra + ']' : ''));
};

// 1. 表头与语言切换的 CSS 契约。
check('the header gains a 备注 column',
      /<th[^>]*>备注<\/th>/.test(html), html.slice(0, 200));
check('the header explains where the note comes from',
      html.includes('title="WorkBuddy 模型目录自带的模型说明"'));
check('English UI hides the Chinese copy',
      html.includes('html[data-lang="en"] #modelsTable .model-desc-zh{display:none}'));
check('Chinese UI hides the English copy',
      html.includes('html:not([data-lang="en"]) #modelsTable .model-desc-en{display:none}'));
check('the sort table knows the new column',
      /modelsTable:\s*\['text', 'text', 'text', 'num'/.test(script));

// 2. 渲染。
const dom = require('./_dom_stub.js');
const tbody = dom.makeElement('tbody');
dom.installDom({
  querySelector: {'#modelsTable tbody': tbody},
  fetch: () => {
    const payload = {current: 'intl', accounts: [], slots: [], data: [],
                     results: [], byAccount: []};
    return Promise.resolve({
      status: 200, ok: true,
      json: () => Promise.resolve(payload),
      text: () => Promise.resolve(JSON.stringify(payload)),
    });
  },
});

const api = new Function(script + `
  window.updateUI = updateUI;
  window.toast = toast;
  return { renderAvailableModels, setFilter: v => { MODEL_CATALOG_FILTER = v; } };`)();

const render = models => {
  global.MODELS_DATA = models;
  window.MODELS_DATA = models;
  api.renderAvailableModels();
  return tbody.innerHTML;
};
const noteCell = out => {
  const m = /data-label="备注">([\s\S]*?)<\/td>/.exec(out);
  return m ? m[1] : '';
};

window.VIEW_REALM = 'intl';
window.MODEL_ALIASES_ENABLED = false;

// 2a. 两种语言都在同一格里，各带完整文本的 title。
let out = render([{
  id: 'hy3-x',
  description_zh: '混元思考模型，具有增强的推理能力',
  description_en: "Hunyuan's thinking model with enhanced reasoning capabilities",
}]);
let cell = noteCell(out);
check('the Chinese copy is rendered', cell.includes('混元思考模型，具有增强的推理能力'), cell);
check('the English copy is rendered',
      cell.includes("Hunyuan's thinking model with enhanced reasoning capabilities"), cell);
check('both copies are marked so the translator leaves them alone',
      (cell.match(/data-no-i18n/g) || []).length === 2, cell);
check('the full Chinese text rides the title',
      cell.includes('title="混元思考模型，具有增强的推理能力"'), cell);

// 2b. 只有中文：英文界面显示「—」，不拿中文冒充英文。
out = render([{id: 'zh-only', description_zh: '只有中文说明'}]);
cell = noteCell(out);
check('Chinese-only keeps the Chinese copy', cell.includes('只有中文说明'), cell);
check('Chinese-only falls back to a dash in the English span',
      /class="model-desc-en"[^>]*>—<\/span>/.test(cell), cell);

// 2c. 只有老的 description：两种语言都用它兜底。
out = render([{id: 'legacy', description: '旧字段说明'}]);
cell = noteCell(out);
check('the legacy description feeds both languages',
      /class="model-desc-zh"[^>]*>旧字段说明<\/span>/.test(cell)
      && /class="model-desc-en"[^>]*>旧字段说明<\/span>/.test(cell), cell);

// 2d. 什么都没有：显示「—」。
out = render([{id: 'empty'}]);
cell = noteCell(out);
check('no description renders a dash', (cell.match(/—/g) || []).length === 2, cell);

// 2e. 中文说明可被筛选框搜到。
api.setFilter('混元');
out = render([
  {id: 'hy3-x', description_zh: '混元思考模型，具有增强的推理能力'},
  {id: 'other', description_zh: '其它模型'},
]);
check('the filter matches the Chinese description',
      out.includes('hy3-x') && !out.includes('>other<'), out.slice(0, 300));
api.setFilter('');

// 2f. 空态 colspan 跟着列数走：备注多一列，对外名称列在开关打开时再多一列。
out = render([]);
check('empty table spans 9 columns when aliases are off',
      out.includes('colspan="9"'), out);
window.MODEL_ALIASES_ENABLED = true;
out = render([]);
check('empty table spans 10 columns when aliases are on',
      out.includes('colspan="10"'), out);
window.MODEL_ALIASES_ENABLED = false;

console.log('model description assertions passed (' + checks + ' checks)');
