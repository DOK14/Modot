const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

module.exports = async ({ win, js, wait, click, request, passed, out }) => {
  const query = selector => "document.querySelector(" + JSON.stringify(selector) + ")";
  const press = async selector => {
    const element = query(selector);
    await wait(element + "?.checkVisibility() && !" + element + ".disabled");
    await js(element + ".click()");
  };
  const post = async (route, body) => {
    const result = await request(route, body);
    assert.equal(result.status, 200, route + " " + JSON.stringify(result.body));
    return result.body;
  };
  const chooseTheme = async value => {
    await click("外观");
    await wait("!!document.querySelector('.settings-dialog [aria-label=主题]')");
    await js("(()=>{const s=document.querySelector('.settings-dialog [aria-label=主题]');s.value="+JSON.stringify(value)+";s.dispatchEvent(new Event('change',{bubbles:true}));})()");
    await wait("document.querySelector('.application-shell')?.classList.contains("+JSON.stringify("theme-"+value)+")");
  };
  const style = async (selector, prop = "backgroundColor") => {
    const element = query(selector);
    await wait("!!"+element);
    return js("getComputedStyle("+element+")["+JSON.stringify(prop)+"]");
  };
  const rgb = value => {
    const channels = value.match(/\d+(?:\.\d+)?/g)?.slice(0, 3).map(Number);
    return value.startsWith("color(srgb ") ? channels?.map(channel => channel * 255) : channels;
  };
  const dark = color => rgb(color)?.every(channel => channel < 112);
  const bright = color => rgb(color)?.every(channel => channel > 145);
  const contrast = (fore, back) => {
    const luminance = value => rgb(value).map(n=>n/255).map(n=>n<=.04045?n/12.92:((n+.055)/1.055)**2.4)
      .reduce((sum,n,i)=>sum+n*[.2126,.7152,.0722][i],0);
    const [low,high]=[luminance(fore),luminance(back)].sort((a,b)=>a-b);
    return (high+.05)/(low+.05);
  };
  const surface = name => press('[data-builtin-app="'+name+'"]');

  await chooseTheme("dark");
  const dialog = ".focused-settings";
  const appearance = {background:await style(dialog),text:await style(dialog,"color"),
    scheme:await style(dialog,"colorScheme"),control:await style(dialog+" [aria-label=主题]")};
  await click("关闭");
  const userBubble = await style(".msg.user .body");
  const userText = await style(".msg.user .body", "color");
  assert.equal(await js("document.querySelectorAll('#feed .msg .av').length"), 0);
  const workspace = path.join(out, "theme-workspace");
  fs.mkdirSync(workspace);
  fs.writeFileSync(path.join(workspace, "theme_check.py"), "def example():\n    return 'hello'\n");
  const project = await post("/api/v2/projects", {name:"主题验收工程"});
  const resources = "/api/v2/projects/" + project.id + "/resources";
  const resource = await post(resources, {kind:"code",path:workspace});
  await post(resources + "/" + resource.id + "/permission", {permission:"read",confirm:true});
  const reloaded = new Promise(resolve => win.webContents.once("did-finish-load", resolve));
  win.webContents.reload();
  await reloaded;
  await wait("document.documentElement.dataset.theme === 'dark' && !!document.querySelector('.surface-navigation')");
  await surface("workbench");
  await press(".workroom-project-picker > summary");
  const projectPicker = query('select[aria-label="工作间项目"]');
  await wait("Array.from(" + projectPicker + ".options).some(option => option.value === " + JSON.stringify(project.id) + ")");
  await js("(() => { const picker = " + projectPicker + "; picker.value = " + JSON.stringify(project.id) +
    "; picker.dispatchEvent(new Event('change', {bubbles:true})); })()");
  const file = "Array.from(document.querySelectorAll('.workbench .file-row')).find(row => row.textContent.includes('theme_check.py'))";
  await wait(file + "?.checkVisibility()");
  await js(file + ".click()");
  const navigation = ".workbench .navigation";
  const selectedFile = ".workbench .file-row[aria-current=page]";
  const keyword = ".workbench .cm-line span";
  await wait(query(keyword) + "?.textContent === 'def'");
  const tools = {navigation:await style(navigation), selected:await style(selectedFile),
    selectedText:await style(selectedFile,"color"), border:await style(navigation,"borderRightColor")};
  const editor = {background:await style(".workbench .cm-editor"), keyword:await style(keyword,"color")};
  await surface("memory");
  await wait("!!document.querySelector('[data-surface=memory]:not([hidden]) .management-page')");
  const memory = await style("[data-surface=memory] .management-page");
  await surface("extensions");
  const catalog = "[data-surface=extensions] .extension-catalog";
  await wait(query(catalog) + "?.checkVisibility()");
  const extensions = await style(catalog);
  await press('[data-catalog-key="nav-applications"]');
  await press('[data-catalog-key="open-tools"]');
  const skillTab = '.catalog-tools .skill-tools-pane [data-tools-section="skills"]';
  const externalTab = '.catalog-tools .skill-tools-pane [data-tools-section="external"]';
  const toolsHeading = '.catalog-tools [data-catalog-heading]';
  await wait(query(toolsHeading) + "?.checkVisibility()");
  await wait(query(skillTab) + "?.getAttribute('aria-pressed') === 'true'");
  const readTab = async selector => ({background:await style(selector), text:await style(selector,"color"),
    scheme:await style(selector,"colorScheme")});
  const skills = {heading:await style(toolsHeading,"color"), tab:await readTab(skillTab)};
  await press(externalTab);
  await wait(query(externalTab) + "?.getAttribute('aria-pressed') === 'true'");
  const external = await readTab(externalTab);
  const values={appearance,userBubble,userText,tools,editor,memory,extensions,skills,external};
  fs.writeFileSync(path.join(out,"theme-computed.json"),JSON.stringify(values,null,2));
  assert.ok(dark(appearance.background)&&bright(appearance.text)&&dark(appearance.control),JSON.stringify(values));
  assert.equal(appearance.scheme,"dark");
  assert.ok(dark(userBubble)&&contrast(userText,userBubble)>=4.5,JSON.stringify(values));
  assert.ok(dark(tools.navigation)&&dark(tools.selected)&&dark(tools.border)&&dark(memory)&&dark(extensions),JSON.stringify(values));
  assert.ok(contrast(tools.selectedText,tools.selected)>=4.5,JSON.stringify(values));
  assert.ok(dark(editor.background)&&contrast(editor.keyword,editor.background)>=4.5,JSON.stringify(values));
  assert.ok(contrast(skills.heading,extensions)>=4.5,JSON.stringify(values));
  for(const tab of [skills.tab,external]){
    assert.equal(tab.scheme,"dark");
    assert.ok(dark(tab.background)&&contrast(tab.text,tab.background)>=4.5,JSON.stringify(values));
  }
  await surface("agent");
  await chooseTheme("light");
  assert.ok(bright(await style(dialog)));
  await click("关闭");
  await surface("workbench");
  assert.ok(bright(await style(selectedFile)));
  await wait(query(keyword) + "?.textContent === 'def'");
  assert.ok(bright(await style(".workbench .cm-editor")));
  assert.notEqual(await style(keyword,"color"),editor.keyword);
  await surface("extensions");
  await wait(query(externalTab) + "?.checkVisibility()");
  assert.ok(bright(await style(catalog)));
  const lightTab = await readTab(externalTab);
  assert.equal(lightTab.scheme,"light");
  assert.ok(bright(lightTab.background)&&contrast(lightTab.text,lightTab.background)>=4.5);
  await surface("agent");
  passed.push("appearance settings, conversation messages, workroom navigation and editor syntax, memory, and React Skills and External Tools switch palette and return to light");
};
