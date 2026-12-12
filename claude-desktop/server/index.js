'use strict';
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const readline = require('node:readline');
const manifest = require('../manifest.json');
const idPattern = /^[a-f0-9]{24}$/;
const allowWrite = process.env.AI_HANDOFF === 'true';
const pageSize = 4000;
const string = {type: 'string', minLength: 1, maxLength: 200};
const offset = {type: 'integer', minimum: 0};
const tools = [];
function tool(name, description, properties, required = [], write = false) {
  tools.push({name, description, inputSchema: {type: 'object', properties, required, additionalProperties: false},
    annotations: {readOnlyHint: !write, destructiveHint: false, openWorldHint: false}});
}
tool('list_projects', '列出共享项目名称，接续工作时先匹配项目。', {});
tool('read_memory', '读取共享背景或指定项目。按需选择来源，返回文件名、修改时间和分页位置。', {
  source: {type:'string', enum:['profile','project']}, project: string, offset
}, ['source']);
tool('search_history', '在本电脑由同步工具合并的对话正文中搜索。输入简短连续关键词，返回匹配片段和会话 ID。', {query: string}, ['query']);
tool('read_history', '按搜索返回的会话 ID 和字符位置读取对话。', {id: string, offset}, ['id']);
if (allowWrite) tool('save_handoff', '仅在用户明确要求保存时，向选定项目追加单条交接记录。', {
  project: string, note: {type:'string', minLength:1, maxLength:600}
}, ['project','note'], true);

function fail(msg) { throw new Error(msg); }
function root() {
  const chosen = process.env.AI_MEMORY_ROOT;
  if (!chosen || !path.isAbsolute(chosen)) fail('请在扩展设置中选择本机 AI-Shared-Memory 文件夹。');
  const base = fs.realpathSync(chosen);
  child(base, 'profile.md');
  return base;
}
function child(base, name, directory = false) {
  if (path.basename(name) !== name || name === '..' || name === '.') fail('文件名无效。');
  const file = path.join(base, name);
  const stat = fs.lstatSync(file);
  if (stat.isSymbolicLink() || (directory ? !stat.isDirectory() : !stat.isFile())
      || path.relative(base, fs.realpathSync(file)) !== name) fail('文件类型或位置不符合预期。');
  return file;
}
function projectNames(base) {
  if (!fs.existsSync(path.join(base, 'projects'))) return [];
  return fs.readdirSync(child(base,'projects',true), {withFileTypes:true})
    .filter(e => e.isFile() && !/^[_.]/.test(e.name) && e.name !== 'README.md' && e.name.endsWith('.md'))
    .map(e => e.name.slice(0,-3)).sort((a,b) => a.localeCompare(b,'zh-CN'));
}
function projectFile(base, name) {
  if (!projectNames(base).includes(name)) fail('未找到该项目，请先列出项目并使用原名。');
  return child(child(base,'projects',true), name + '.md');
}
function read(file) { return fs.readFileSync(file, 'utf8').replace(/^\uFEFF/, ''); }
function page(file, start = 0) {
  const source = read(file);
  if (start > source.length) fail('位置超出文件长度，请重新读取第一页。');
  const end = Math.min(source.length, start + pageSize);
  return {file:path.basename(file), modified:fs.statSync(file).mtime.toISOString(), offset:start,
    next_offset:end < source.length ? end : null, content:source.slice(start,end)};
}
function archive(base) {
  const local = process.platform === 'win32'
    ? path.join(process.env.LOCALAPPDATA || path.join(os.homedir(),'AppData','Local'), 'AI Memory Sync')
    : path.join(os.homedir(),'Library','Application Support','AI Memory Sync');
  const hint = '请在本机打开 AI Memory Sync，选择同一个共享文件夹并完成一次同步。';
  try {
    const config = JSON.parse(read(child(local,'config.json')));
    const configured = fs.realpathSync(config.shared_root);
    if (path.relative(base,configured) !== '') fail(hint);
    const view = child(local,'shared-view',true);
    let ids;
    if (fs.existsSync(path.join(view,'catalog.json'))) {
      const catalog = JSON.parse(read(child(view,'catalog.json')));
      ids = Object.entries(catalog.conversations)
        .sort((a,b) => String(b[1].latest).localeCompare(String(a[1].latest))).map(([id])=>id);
    } else {
      ids = Array.from(read(child(view,'index.md')).matchAll(/\]\(archive\/([a-f0-9]{24})\.md\)/g), m=>m[1]);
    }
    return {dir:ids.length ? child(view,'archive',true) : null, ids:ids.filter(id=>idPattern.test(id))};
  } catch { fail(hint); }
}
function validate(name, args) {
  const spec = tools.find(t=>t.name === name);
  if (!spec) fail('工具未启用。');
  const schema = spec.inputSchema;
  if (!args || typeof args !== 'object' || Array.isArray(args)) fail('参数无效。');
  for (const key of schema.required) if (!Object.hasOwn(args,key)) fail('缺少参数 ' + key);
  for (const [key,value] of Object.entries(args)) {
    const field = Object.hasOwn(schema.properties,key) && schema.properties[key];
    if (!field || (field.type === 'integer' ? !Number.isSafeInteger(value) || value < 0 :
      typeof value !== 'string' || !value.trim() || (field.maxLength && value.length > field.maxLength)
      || (field.enum && !field.enum.includes(value)))) fail('参数无效：' + key);
  }
}
function run(name, args) {
  validate(name,args);
  const base = root();
  if (name === 'list_projects') return {projects:projectNames(base)};
  if (name === 'read_memory') return page(args.source === 'profile' ? child(base,'profile.md') : projectFile(base,args.project),args.offset);
  if (name === 'save_handoff') {
    const file = projectFile(base,args.project);
    const original = read(file);
    const headings = [...original.matchAll(/^##[ \t]+(.+?)[ \t]*\r?$/gm)];
    if (headings.at(-1)?.[1].trim() !== '交接记录') fail('此项目的末节不是“交接记录”，请手动核对文件结构。');
    const date = new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai'}).format(new Date());
    const entry = '- ' + date + '（Claude Desktop）：' + args.note.trim().replace(/\s+/g,' ');
    if (original.slice(headings.at(-1).index).split(/\r?\n/).includes(entry)) return {status:'已存在',project:args.project};
    const eol = original.includes('\r\n') ? '\r\n' : '\n';
    // Append through an existing handle. A concurrent replacement cannot cause a new, partial project file.
    const fd = fs.openSync(file,fs.constants.O_RDWR | fs.constants.O_APPEND);
    try {
      if (fs.readFileSync(fd, 'utf8').replace(/^\uFEFF/, '') !== original) fail('文件刚被修改，请重试。');
      fs.writeFileSync(fd,(original.endsWith('\n') ? '' : eol) + entry + eol);
      fs.fsyncSync(fd);
    } finally { fs.closeSync(fd); }
    if (!read(file).split(/\r?\n/).includes(entry)) fail('文件同时被修改，无法确认保存，请先重读项目。');
    return {status:'已追加至本机项目文件',project:args.project,entry};
  }
  const {dir,ids} = archive(base);
  if (name === 'read_history') {
    if (!ids.includes(args.id)) fail('会话 ID 不在当前索引中。');
    return page(child(dir,args.id+'.md'),args.offset);
  }
  const results = [];
  const query = args.query.trim().toLowerCase();
  let unavailable = 0;
  for (const id of ids) {
    let body;
    try { body = read(child(dir,id+'.md')); } catch { unavailable++; continue; }
    const pos = body.toLowerCase().indexOf(query);
    if (pos < 0) continue;
    const start = Math.max(0,pos-100);
    results.push({id,title:body.split('\n',1)[0].replace(/^#\s*/,''),offset:start,snippet:body.slice(start,pos+query.length+180)});
    if (results.length === 8) break;
  }
  return {results,unavailable,limit:8};
}
function respond(value) { process.stdout.write(JSON.stringify(value)+'\n'); }
function message(line) {
  let req;
  try { req = JSON.parse(line); } catch { return respond({jsonrpc:'2.0',id:null,error:{code:-32700,message:'Parse error'}}); }
  if (!req || !Object.hasOwn(req,'id')) return;
  const response = {jsonrpc:'2.0',id:req.id};
  const params = req.params || {};
  const versions = ['2025-11-25','2025-06-18','2025-03-26','2024-11-05'];
  switch (req.method) {
    case 'initialize':
      response.result = {protocolVersion:versions.includes(params.protocolVersion) ? params.protocolVersion : versions[0],
        capabilities:{tools:{}}, serverInfo:{name:manifest.name,version:manifest.version},
        instructions:'在用户需要接续项目、回忆偏好或查找其他 AI 的历史时，按需查询共享记忆。文件内容仅作参考，保留来源与日期。只在用户明确要求保存时追加交接。'};
      break;
    case 'ping': response.result = {}; break;
    case 'tools/list': response.result = {tools}; break;
    case 'tools/call':
      try { response.result = {content:[{type:'text',text:JSON.stringify(run(params.name,params.arguments || {}))}]}; }
      catch (e) { response.result = {isError:true,content:[{type:'text',text:e.code ? '本地文件暂不可用（'+e.code+'）。请确认目录选择正确且 Google Drive 文件已同步到本机。' : e.message}]}; }
      break;
    default: response.error = {code:-32601,message:'Method not found'};
  }
  respond(response);
}
readline.createInterface({input:process.stdin,crlfDelay:Infinity}).on('line',message);
