// Portable regressions: actual TypeScript source with mocked Figma/UI boundaries.
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const root = path.resolve(__dirname, '..');
const ts = require(path.join(root, 'figma-plugin/node_modules/typescript'));
const plain = value => JSON.parse(JSON.stringify(value));
let id = 0;
function node(type, props = {}) {
  return { id: `1:${++id}`, name: type, type, visible: true, removed: false,
    width: 40, height: 20, absoluteTransform: [[1,0,0],[0,1,0]],
    fills: [], strokes: [], children: [], exportAsync: async () => new Uint8Array([1,2,3]), ...props };
}
function environment(frame) {
  const messages = [];
  const logs = [];
  const downloads = [];
  const blobs = new Map();
  const elements = Object.fromEntries(['status','actions','download-btn','copy-btn','size-info','start-btn','scale-select','error-log-btn'].map(k => [k, {
    disabled:false, value:'2', textContent:'', style:{}, handlers:{},
    addEventListener(k, fn) { this.handlers[k] = fn; },
  }]));
  const figma = { mixed:Symbol('mixed'), root:{name:'test'}, currentPage:{selection:[frame]},
    on(k, fn) { this[k] = fn; }, showUI(){}, notify(){}, closePlugin(){},
    base64Encode: bytes => Buffer.from(bytes).toString('base64'),
    ui:{postMessage(msg) { messages.push(msg); ui.window.onmessage({data:{pluginMessage:msg}}); }},
  };
  const ui = vm.createContext({ document:{getElementById:k => elements[k],
    body:{appendChild(){},removeChild(){}}, createElement() {
      return {click() { downloads.push({name:this.download,blob:blobs.get(this.href)}); }};
    }}, window:{}, Blob, URL:{
      createObjectURL(blob) { const url = `blob:${blobs.size}`; blobs.set(url,blob); return url; },
      revokeObjectURL(url) { blobs.delete(url); },
    },
    parent:{postMessage:envelope => figma.ui.onmessage(envelope.pluginMessage)}, navigator:{} });
  const plugin = vm.createContext({figma, __html__:'', console:{...console,error(...args) {logs.push(args);}}});
  for (const [file, context] of [['ui.ts',ui],['plugin.ts',plugin]]) {
    vm.runInContext(ts.transpileModule(fs.readFileSync(path.join(root,'figma-plugin/src',file),'utf8'), {
      compilerOptions:{target:ts.ScriptTarget.ES2017,module:ts.ModuleKind.None},
    }).outputText,context);
  }
  figma.run({command:'export-frames'});
  return {plugin,figma,messages,elements,logs,downloads,blobs, async request() {
    elements['start-btn'].disabled = true; elements['scale-select'].disabled = true;
    await figma.ui.onmessage({type:'start-export',scale:2});
  }};
}
(async () => {
  const solid = {type:'SOLID',color:{r:1,g:0,b:0}};
  const vector = node('VECTOR',{fills:[solid]});
  const photo = node('RECTANGLE',{fills:[{type:'IMAGE'}]});
  const inner = node('VECTOR',{fills:[solid]});
  const group = node('GROUP',{children:[inner]});
  const frame = node('FRAME',{children:[vector,photo,group]});
  const env = environment(frame);
  await env.request();
  const payload = JSON.parse(env.messages.find(m => m.type === 'export-complete').data);
  assert.deepEqual(Object.keys(payload._exportedImages).sort(),[vector.id,photo.id,group.id].sort());
  assert.equal(payload.nodes[frame.id].document.children[2].children[0].id,inner.id);
  env.elements['download-btn'].handlers.click();
  assert.equal(env.downloads.at(-1).name,'FRAME.json');
  assert.equal(env.downloads.at(-1).blob.type,'application/json');
  assert.deepEqual(JSON.parse(await env.downloads.at(-1).blob.text()),payload);
  assert.equal(env.blobs.size,0);

  const firstTextStyle = {
    fontName:{family:'Roboto',style:'Semi Bold'}, fontSize:20,
    letterSpacing:{unit:'PERCENT',value:5}, lineHeight:{unit:'PERCENT',value:150}, fills:[solid],
  };
  for (const kind of ['uniform','mixed-font','mixed-properties','missing-font-style','empty','empty-mixed']) {
    const empty = kind.startsWith('empty');
    const text = node('TEXT', {...firstTextStyle,
      characters:empty ? '' : 'Hello', textAlignHorizontal:'LEFT', textAlignVertical:'TOP',
      getStyledTextSegments(fields,start,end) {
        assert.ok(!empty,'Empty text must not query character ranges');
        assert.equal(start,0); assert.equal(end,1);
        return [{characters:'H',start,end,...Object.fromEntries(fields.map(field => [field,firstTextStyle[field]]))}];
      },
    });
    const textFrame = node('FRAME',{children:[text]});
    const e = environment(textFrame);
    if (kind.startsWith('mixed') || kind === 'empty-mixed') text.fontName = e.figma.mixed;
    if (kind === 'mixed-properties' || kind === 'empty-mixed') {
      for (const field of ['fontSize','letterSpacing','lineHeight','fills']) text[field] = e.figma.mixed;
    }
    if (kind === 'missing-font-style') text.fontName = {family:'Roboto'};
    // A range getter can still return mixed; the old cast makes style undefined.
    text.getRangeFontName = () => e.figma.mixed;
    for (const getter of ['getRangeFontSize','getRangeLetterSpacing','getRangeLineHeight','getRangeFills']) {
      text[getter] = () => {throw Error(`Unexpected ${getter} call`);};
    }
    await e.request();
    assert.equal(e.messages.at(-1).type,'export-complete',`${kind}: ${e.elements.status.textContent}`);
    const exported = JSON.parse(e.messages.at(-1).data).nodes[textFrame.id].document.children[0];
    assert.equal(exported.characters,text.characters);
    assert.deepEqual(exported.style,kind === 'empty-mixed' ? {
      fontFamily:'Inter',fontPostScriptName:'Inter-Regular',fontWeight:400,fontSize:14,
      textAlignHorizontal:'LEFT',textAlignVertical:'TOP',letterSpacing:0,lineHeightPx:16.8,lineHeightUnit:'INTRINSIC_%',
    } : {
      fontFamily:'Roboto',fontPostScriptName:'Roboto-SemiBold',fontWeight:600,fontSize:20,
      textAlignHorizontal:'LEFT',textAlignVertical:'TOP',letterSpacing:1,lineHeightPx:30,lineHeightUnit:'FONT_SIZE_%',
    });
    assert.deepEqual(exported.fills,kind === 'empty-mixed' ? [] : [solid]);
  }

  const matrices = [
    [[1,0,0],[0,1,0]], [[0,1,0],[-1,0,1]],
    [[2,0,-0.25],[0,3,0.125]], [[1,0.6,0.2],[0,0.8,-0.1]],
    [[Math.SQRT1_2,Math.SQRT1_2,0],[-Math.SQRT1_2,Math.SQRT1_2,0.5]],
  ];
  for (const type of ['GRADIENT_LINEAR','GRADIENT_RADIAL','GRADIENT_ANGULAR','GRADIENT_DIAMOND']) {
    for (const matrix of matrices) {
      const paint = {type,gradientTransform:matrix,gradientStops:[]};
      const handles = env.plugin.shallowClonePaint(paint).gradientHandlePositions;
      const expected = [[type === 'GRADIENT_LINEAR' ? 0 : 0.5,0.5],[1,0.5],[type === 'GRADIENT_LINEAR' ? 0 : 0.5,1]];
      handles.forEach((p,i) => {
        assert.ok(Math.abs(matrix[0][0]*p.x+matrix[0][1]*p.y+matrix[0][2]-expected[i][0])<1e-12);
        assert.ok(Math.abs(matrix[1][0]*p.x+matrix[1][1]*p.y+matrix[1][2]-expected[i][1])<1e-12);
      });
      assert.deepEqual(paint.gradientTransform,matrix);
    }
  }
  const vertical = plain(env.plugin.shallowClonePaint({type:'GRADIENT_LINEAR',gradientTransform:matrices[1]}).gradientHandlePositions);
  assert.deepEqual(vertical.slice(0,2),[{x:0.5,y:0},{x:0.5,y:1}]);
  assert.throws(() => env.plugin.shallowClonePaint({type:'GRADIENT_LINEAR',gradientTransform:[[0,0,0],[0,0,0]]}),/singular/);
  for (const [matrix,expected] of [
    [[[1,0,100],[0,-1,200]],{x:100,y:180,width:40,height:20}],
    [[[-1,0,100],[0,1,200]],{x:60,y:200,width:40,height:20}],
    [[[1,0.6,100],[0,0.8,200]],{x:100,y:200,width:52,height:16}],
    [[[1,0,100],[0,1,200]],{x:100,y:200,width:40,height:20}],
  ]) assert.deepEqual(plain(env.plugin.computeBoundingBox(node('RECTANGLE',{absoluteTransform:matrix}))),expected);
  const rendered = node('VECTOR',{absoluteRenderBounds:{x:-5,y:-3,width:50,height:26}});
  assert.deepEqual(plain(env.plugin.serializeAndCollect(rendered,0,[]).serialized.absoluteRenderBounds),rendered.absoluteRenderBounds);

  const classifiers = [];
  for (const type of ['FRAME','COMPONENT','INSTANCE']) {
    for (const props of [{strokes:[solid]},{strokes:[{...solid,visible:false}]},{strokes:[solid],visible:false},{fills:[solid]},{}]) {
      const n = node(type,props); classifiers.push(n);
      assert.equal(env.plugin.classifyNode(n), n.visible && (n.fills.length || n.strokes.some(s => s.visible !== false)) ? 'background':'skip');
    }
  }
  const py = spawnSync(process.env.PYTHON || 'python3',['-c',
    'import sys,json;sys.path.insert(0,sys.argv[1]);from figma_utils import classify_node;print(json.dumps([classify_node(n) for n in json.load(sys.stdin)]))',
    path.join(root,'skills/figma-to-android/script')],{input:JSON.stringify(classifiers),encoding:'utf8'});
  assert.equal(py.status,0,py.stderr);
  assert.deepEqual(JSON.parse(py.stdout),classifiers.map(n => env.plugin.classifyNode(n)));

  for (const failure of ['sync','async']) {
    const bad = node('VECTOR',{fills:[solid],exportAsync:() => {
      if (failure === 'sync') throw Error('PNG sync');
      return Promise.reject(Error('PNG async'));
    }});
    const e = environment(node('FRAME',{children:[bad]}));
    await e.request();
    assert.ok(!e.messages.some(m => m.type === 'export-complete'));
    assert.match(e.messages.at(-1).message,/Required PNG.*vector_1_/);
    assert.match(e.messages.at(-1).details,/Stage: exporting images/);
    assert.match(e.messages.at(-1).details,/Node: not applicable/);
    assert.equal(e.elements['start-btn'].disabled,false);
    assert.equal(e.elements['scale-select'].disabled,false);
    bad.exportAsync = async () => new Uint8Array([1]);
    await e.request();
    assert.equal(e.messages.at(-1).type,'export-complete');
  }
  const getter = node('TEXT',{name:'Broken text'});
  Object.defineProperty(getter,'absoluteTransform',{get(){throw Error('removed getter');}});
  const failed = environment(node('FRAME',{name:'Export target',children:[getter]}));
  await failed.request();
  assert.match(failed.messages.at(-1).message,/removed getter/);
  const details = failed.messages.at(-1).details;
  assert.match(details,/Stage: serializing nodes/);
  assert.ok(details.includes('Export target'));
  assert.ok(details.includes('Broken text'));
  assert.ok(details.includes(getter.id));
  assert.match(details,/Error: removed getter/);
  assert.match(details,/at /);
  assert.ok(failed.logs.some(args => args.join('\n').includes(details)));
  assert.equal(failed.elements['error-log-btn'].style.display,'inline-block');
  failed.elements['error-log-btn'].handlers.click();
  assert.equal(failed.downloads.at(-1).name,'figma-export-error.txt');
  assert.equal(await failed.downloads.at(-1).blob.text(),details);
  assert.equal(failed.blobs.size,0);
  assert.equal(failed.elements['start-btn'].disabled,false);
  const noStack = node('FRAME',{name:'Next target'});
  Object.defineProperty(noStack,'absoluteTransform',{get(){throw 'No stack';}});
  failed.figma.currentPage.selection = [noStack];
  await failed.request();
  assert.match(failed.messages.at(-1).details,/Stack unavailable in this Figma runtime/);
  assert.ok(failed.messages.at(-1).details.includes('Next target'));
  assert.ok(!failed.messages.at(-1).details.includes('Broken text'));
  failed.figma.currentPage.selection = [];
  await failed.request();
  assert.match(failed.messages.at(-1).message,/Select a FRAME/);
  failed.figma.currentPage.selection = [node('FRAME')];
  await failed.request();
  assert.equal(failed.messages.at(-1).type,'export-complete');
  assert.equal(failed.elements['error-log-btn'].style.display,'none');

  const optional = environment(node('FRAME',{exportAsync:async () => {throw Error('screenshot failed');}}));
  await optional.request();
  assert.equal(optional.messages.at(-1).type,'export-complete');
  assert.match(optional.elements.status.textContent,/Warning:.*screenshot/);
  assert.ok(JSON.parse(optional.messages.at(-1).data)._exportWarnings.length);
  console.log('PASS: export IDs; six text style cases; 20 gradient transforms; four bounds; render bounds; 15 classifier parity cases; sync/async/getter recovery; downloadable error context/stack; reselection; screenshot warning');
})().catch(error => {console.error(error);process.exitCode=1;});
