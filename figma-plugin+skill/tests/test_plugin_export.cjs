// Portable regressions: actual TypeScript source with mocked Figma/UI boundaries.
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname, '..');
const ts = require(path.join(root, 'figma-plugin/node_modules/typescript'));
const plain = value => JSON.parse(JSON.stringify(value));
// Real 1×1 PNG; dimensions are read from IHDR, never inferred from scale.
const png = new Uint8Array(Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4////fwAJ+wP9KobjigAAAABJRU5ErkJggg==', 'base64'));
let id = 0;
function node(type, props = {}) {
  return { id: `1:${++id}`, name: type, type, visible: true, removed: false,
    width: 40, height: 20, absoluteTransform: [[1,0,0],[0,1,0]],
    fills: [], strokes: [], children: [], exportAsync: async () => png, ...props };
}
function environment(frame, pageChildren = [frame]) {
  const messages = [];
  const logs = [];
  const downloads = [];
  const blobs = new Map();
  const elements = Object.fromEntries(['status','actions','download-btn','copy-btn','size-info','start-btn','scale-select','error-log-btn','frame-select','frame-info','warnings','export-warning-details','export-warnings','refresh-btn','missing-fonts-checkbox','missing-fonts-info'].map(k => [k, {
    disabled:false, checked:false, value:'2', _text:'', style:{}, handlers:{}, options: [],
    get textContent() { return this._text; },
    set textContent(value) { this._text = value; if (value === '') this.options = []; },
    get selectedOptions() { return this.options.filter(option => option.selected); },
    appendChild(option) { this.options.push(option); },
    addEventListener(k, fn) { this.handlers[k] = fn; },
  }]));
  const figma = { mixed:Symbol('mixed'), root:{name:'test'}, currentPage:{selection:[frame], children:pageChildren, on(){}, off(){}},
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
    parent:{postMessage:envelope => figma.ui.onmessage?.(envelope.pluginMessage)}, navigator:{} });
  const plugin = vm.createContext({figma, __html__:'', console:{...console,error(...args) {logs.push(args);}}});
  for (const [file, context] of [['ui.ts',ui],['plugin.ts',plugin]]) {
    vm.runInContext(ts.transpileModule(fs.readFileSync(path.join(root,'figma-plugin/src',file),'utf8'), {
      compilerOptions:{target:ts.ScriptTarget.ES2017,module:ts.ModuleKind.None},
    }).outputText,context);
  }
  figma.run({command:'export-frames'});
  return {plugin,figma,messages,elements,logs,downloads,blobs, async request(extra = {}) {
    elements['start-btn'].disabled = true; elements['scale-select'].disabled = true;
    await figma.ui.onmessage({type:'start-export',scale:2,...extra});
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
  assert.match(env.elements.status.textContent,/Download requested.*Confirm the save/);
  assert.doesNotMatch(env.elements.status.textContent,/^Saved /);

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
        assert.equal(start,0); assert.equal(end,text.characters.length);
        return [{characters:text.characters,start,end,...Object.fromEntries(fields.map(field => [field,firstTextStyle[field]]))}];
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
    assert.equal(exported.textRuns.length,empty ? 0 : 1);
    assert.deepEqual(Object.fromEntries(['fontFamily','fontPostScriptName','fontWeight','fontSize','textAlignHorizontal','textAlignVertical','letterSpacing','lineHeightPx','lineHeightUnit'].map(key => [key,exported.style[key]])),kind === 'empty-mixed' ? {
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

  for (const type of ['FRAME','COMPONENT','INSTANCE']) {
    for (const props of [{strokes:[solid]},{strokes:[{...solid,visible:false}]},{strokes:[solid],visible:false},{fills:[solid]},{}]) {
      const n = node(type,props);
      assert.equal(env.plugin.classifyNode(n), n.visible && (n.fills.length || n.strokes.some(s => s.visible !== false)) ? 'background':'skip');
    }
  }

  for (const failure of ['sync','async']) {
    const bad = node('VECTOR',{fills:[solid],exportAsync:() => {
      if (failure === 'sync') throw Error('PNG sync');
      return Promise.reject(Error('PNG async'));
    }});
    const e = environment(node('FRAME',{children:[bad]}));
    await e.request();
    assert.ok(!e.messages.some(m => m.type === 'export-complete'));
    assert.match(e.messages.at(-1).message,/Required PNG.*img_1_/);
    assert.match(e.messages.at(-1).details,/Stage: exporting images/);
    assert.match(e.messages.at(-1).details,/Node: not applicable/);
    assert.equal(e.elements['start-btn'].disabled,false);
    assert.equal(e.elements['scale-select'].disabled,false);
    bad.exportAsync = async () => png;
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

  // New versioned contract preserves local geometry, original units and all UTF-16 runs.
  const runs = [
    {start:0,end:3,characters:'A😀',...firstTextStyle,fontName:{family:'Roboto',style:'Extra Bold'}},
    {start:3,end:4,characters:'B',...firstTextStyle,fontSize:30,fontName:{family:'Roboto',style:'Light Italic'}},
  ];
  const rotatedText = node('TEXT',{...firstTextStyle,characters:'A😀B',textAutoResize:'HEIGHT',
    absoluteTransform:[[0,-1,100],[1,0,200]], textAlignHorizontal:'CENTER',textAlignVertical:'TOP',
    getStyledTextSegments:(_fields,start,end) => { assert.equal(start,0); assert.equal(end,4); return runs; },
  });
  const skewText = node('TEXT',{...rotatedText,id:'affine:2',absoluteTransform:[[1,.5,0],[0,1,0]]});
  const scaledText = node('TEXT',{...rotatedText,id:'affine:3',absoluteTransform:[[2,0,0],[0,3,0]]});
  const mirroredText = node('TEXT',{...rotatedText,id:'affine:4',absoluteTransform:[[-1,0,0],[0,1,0]]});
  const rootFrame = node('FRAME',{children:[rotatedText,skewText,scaledText,mirroredText],
    layoutMode:'VERTICAL',layoutSizingHorizontal:'FIXED',layoutSizingVertical:'HUG',
    primaryAxisSizingMode:'AUTO',counterAxisSizingMode:'FIXED',primaryAxisAlignItems:'CENTER',
    paddingTop:12,itemSpacing:8,minWidth:0,maxWidth:240,minHeight:10,maxHeight:null,boundVariables:{itemSpacing:{type:'VARIABLE_ALIAS',id:'VariableID:1'}},
  });
  const contract = environment(rootFrame);
  await contract.request();
  const c = JSON.parse(contract.messages.at(-1).data);
  assert.equal(c.schemaVersion,1); assert.equal(c.exporterVersion,'1.1.0');
  assert.ok(c.capabilities.includes('text-runs-utf16'));
  const doc = c.nodes[rootFrame.id].document;
  assert.deepEqual(doc.localSize,{width:40,height:20});
  assert.deepEqual(doc.absoluteTransform,rootFrame.absoluteTransform);
  assert.equal(doc.layoutSizingVertical,'HUG'); assert.equal(doc.paddingTop,12);
  assert.deepEqual([doc.minWidth,doc.maxWidth,doc.minHeight,doc.maxHeight],[0,240,10,null]);
  assert.deepEqual(doc.boundVariables,rootFrame.boundVariables);
  const rt = doc.children[0];
  assert.equal(rt.textAutoResize,'HEIGHT'); assert.equal(rt.style.fontStyle,'Extra Bold');
  assert.equal(rt.style.fontWeight,800); assert.equal(rt.textRuns[1].style.fontWeight,300);
  assert.deepEqual(rt.style.letterSpacingRaw,{unit:'PERCENT',value:5});
  assert.deepEqual(rt.style.lineHeightRaw,{unit:'PERCENT',value:150});
  assert.deepEqual(rt.textRuns.map(run => [run.start,run.end,run.characters]),[[0,3,'A😀'],[3,4,'B']]);
  assert.equal(c._exportPlan[rotatedText.id].renderMode,'native');
  assert.equal(c._exportPlan[rotatedText.id].reasonCode,'text-style-approximation');
  assert.equal(c._exportPlan[rotatedText.id].decisionSource,'automatic-style-approximation');
  assert.equal(c._exportPlan[rotatedText.id].reason,'unsupported-text-runs: mixed-font-size');
  assert.ok(!c._exportedImages[rotatedText.id]);
  for (const [text,reason] of [[skewText,'skew'],[scaledText,'nonuniform-scale'],[mirroredText,'reflection-or-singular']]) {
    const plan = c._exportPlan[text.id];
    assert.equal(plan.renderMode,'raster'); assert.equal(plan.assetRef,text.id);
    assert.equal(plan.reason,`unsupported-relative-affine: ${reason}`);
    assert.equal(plan.reasonCode,'unsupported-affine');
    assert.equal(plan.decisionSource,'automatic-geometry-fallback');
    assert.equal(plan.semanticLabel,'A😀B'); assert.ok(c._exportedImages[text.id]);
    assert.equal(c._assetManifest[text.id].width,1); assert.equal(c._assetManifest[text.id].height,1);
    assert.equal(c._assetManifest[text.id].exportScale,2);
    assert.equal(c._assetManifest[text.id].drawableName,`img_${text.id.replace(':','_')}`);
  }
  // Root transforms are factored out before deciding whether text needs a raster fallback.
  const rootSkew = node('FRAME',{absoluteTransform:[[1,.5,0],[0,1,0]]});
  assert.equal(contract.plugin.unsupportedTextTransform(skewText,rootSkew),undefined);
  assert.equal(contract.elements['start-btn'].disabled,false);
  assert.equal(contract.elements['scale-select'].disabled,false);
  await contract.request(); assert.equal(contract.messages.at(-1).type,'export-complete');

  // Uniform typography keeps simple bold/italic/color spans native at each quarter turn.
  const basicRuns = [
    {start:0,end:3,characters:'A😀',...firstTextStyle,fontName:{family:'Roboto',style:'Regular'}},
    {start:3,end:4,characters:'B',...firstTextStyle,fontName:{family:'Roboto',style:'Bold Italic'},
      fills:[{type:'SOLID',color:{r:0,g:0,b:1}}]},
  ];
  const quarterTurns = [[[1,0,0],[0,1,0]],[[0,-1,100],[1,0,200]],[[-1,0,100],[0,-1,200]],[[0,1,100],[-1,0,200]]];
  for (const transform of quarterTurns) {
    const basic = node('TEXT',{...rotatedText,id:`basic:${++id}`,absoluteTransform:transform,
      getStyledTextSegments:() => basicRuns});
    const e = environment(node('FRAME',{children:[basic]}));
    await e.request();
    const output = JSON.parse(e.messages.at(-1).data);
    assert.equal(output._exportPlan[basic.id].renderMode,'native');
    assert.ok(!output._exportedImages[basic.id]);
    assert.equal(output.nodes[e.figma.currentPage.selection[0].id].document.children[0].textRuns.length,2);
  }
  for (const [field,value,reason] of [
    ['fontName',{family:'Other Family',style:'Regular'},'mixed-font-family'],
    ['fontSize',30,'mixed-font-size'],
    ['letterSpacing',{unit:'PIXELS',value:3},'mixed-letter-spacing'],
    ['lineHeight',{unit:'PIXELS',value:40},'mixed-line-height'],
    ['textDecoration','UNDERLINE','text-decoration'],
    ['textCase','UPPER','text-case'],
    ['listOptions',{type:'ORDERED'},'list'],
  ]) {
    const mixed = node('TEXT',{...rotatedText,id:`mixed:${++id}`,absoluteTransform:quarterTurns[0],
      getStyledTextSegments:() => [basicRuns[0],{...basicRuns[1],[field]:value}]});
    const e = environment(node('FRAME',{children:[mixed]}));
    await e.request();
    const output = JSON.parse(e.messages.at(-1).data);
    assert.equal(output._exportPlan[mixed.id].renderMode,'native');
    assert.equal(output._exportPlan[mixed.id].reasonCode,'text-style-approximation');
    assert.equal(output._exportPlan[mixed.id].decisionSource,'automatic-style-approximation');
    assert.ok(output._exportPlan[mixed.id].reason.endsWith(reason));
    assert.equal(output._exportPlan[mixed.id].semanticLabel,mixed.characters);
    assert.ok(!output._assetManifest[mixed.id]); assert.ok(!output._exportedImages[mixed.id]);
    assert.equal(output.nodes[e.figma.currentPage.selection[0].id].document.children[0].characters,mixed.characters);
    assert.ok(output._exportWarnings.some(warning => warning.includes(mixed.id) && warning.includes('Text remains editable')));
    assert.equal(output.nodes[e.figma.currentPage.selection[0].id].document.children[0].textRuns.length,2);
    mixed.exportAsync = async () => {throw Error('Native style approximation must not request a text PNG');};
    await e.request();
    assert.equal(e.messages.at(-1).type,'export-complete');
  }
  // Raster ownership stays on the ancestor even when descendants independently need fallback.
  const rasterAncestor = node('GROUP',{fills:[{type:'IMAGE'}],children:[skewText]});
  const coveredEnv = environment(node('FRAME',{children:[rasterAncestor]}));
  await coveredEnv.request();
  const coveredOutput = JSON.parse(coveredEnv.messages.at(-1).data);
  assert.equal(coveredOutput._exportPlan[rasterAncestor.id].renderMode,'raster');
  assert.deepEqual(coveredOutput._exportPlan[skewText.id],{
    classification:'text',renderMode:'skip',reason:'covered-by-raster-ancestor',
  });
  assert.ok(!coveredOutput._assetManifest[skewText.id]);
  for (const [id,plan] of Object.entries(coveredOutput._exportPlan)) {
    if (plan.renderMode === 'raster') { assert.ok(coveredOutput._assetManifest[plan.assetRef]); assert.ok(coveredOutput._exportedImages[plan.assetRef]); }
    else assert.ok(!plan.assetRef,`${id} cannot reference an unrendered asset`);
  }

  // The user-selected missing-font fallback depends only on Figma's explicit boolean flag.
  function missingFontText(characters, hasMissingFont) {
    return node('TEXT',{...firstTextStyle,characters,hasMissingFont,textAutoResize:'NONE',
      textAlignHorizontal:'LEFT',textAlignVertical:'TOP',
      getStyledTextSegments:() => [{start:0,end:characters.length,characters,...firstTextStyle}]});
  }
  const missingFont = missingFontText('Accessible 😀 text',true);
  const availableFont = missingFontText('Available text',false);
  availableFont.fills = [{type:'SOLID',color:{r:1,g:0,b:0,a:0.5}}];
  availableFont.getStyledTextSegments = () => [{start:0,end:availableFont.characters.length,
    characters:availableFont.characters,...firstTextStyle,fills:availableFont.fills}];
  const unknownFont = missingFontText('No missing-font inference',undefined);
  const missingFrame = node('FRAME',{width:360,height:800,children:[missingFont,availableFont,unknownFont]});
  const missingEnv = environment(missingFrame);
  assert.equal(missingEnv.elements['missing-fonts-checkbox'].checked,false);
  assert.doesNotMatch(fs.readFileSync(path.join(root,'figma-plugin/src/ui.html'),'utf8'),/id="missing-fonts-checkbox"[^>]*\bchecked\b/);
  assert.match(missingEnv.elements['missing-fonts-info'].textContent,/1 text nodes with missing fonts.*native text enabled/);
  for (const extra of [{},{exportOptions:{}}]) {
    await missingEnv.request(extra);
    const nativeDefault = JSON.parse(missingEnv.messages.at(-1).data);
    assert.equal(nativeDefault._exportOptions.rasterizeMissingFonts,false);
    assert.equal(nativeDefault._exportPlan[missingFont.id].renderMode,'native');
    assert.equal(nativeDefault.nodes[missingFrame.id].document.children[0].hasMissingFont,true);
    assert.ok(!nativeDefault._exportedImages[missingFont.id]);
  }
  const directDefault = await missingEnv.plugin.exportFrame(missingFrame);
  assert.equal(directDefault._exportOptions.rasterizeMissingFonts,false);
  assert.equal(directDefault._exportPlan[missingFont.id].renderMode,'native');
  missingEnv.elements['missing-fonts-checkbox'].checked = true;
  missingEnv.elements['missing-fonts-checkbox'].handlers.change();
  assert.match(missingEnv.elements['missing-fonts-info'].textContent,/1 text nodes with missing fonts.*images enabled/);
  missingEnv.elements['start-btn'].handlers.click();
  await new Promise(resolve => setImmediate(resolve));
  const missingOn = JSON.parse(missingEnv.messages.at(-1).data);
  assert.equal(missingOn._exportOptions.rasterizeMissingFonts,true);
  assert.deepEqual(missingOn._exportPlan[missingFont.id],{
    classification:'text',renderMode:'raster',assetRef:missingFont.id,reason:'missing-font',
    reasonCode:'missing-font',decisionSource:'explicit-static-option',semanticLabel:missingFont.characters,
  });
  const missingDoc = missingOn.nodes[missingFrame.id].document.children[0];
  assert.equal(missingDoc.hasMissingFont,true); assert.equal(missingDoc.characters,missingFont.characters);
  assert.equal(missingDoc.textRuns[0].characters,missingFont.characters);
  assert.ok(missingOn._exportedImages[missingFont.id]); assert.ok(missingOn._assetManifest[missingFont.id]);
  assert.equal(missingOn._exportPlan[availableFont.id].renderMode,'native');
  assert.equal(missingOn._exportPlan[unknownFont.id].renderMode,'native');
  assert.equal(missingEnv.elements['missing-fonts-checkbox'].disabled,false);
  missingEnv.elements['missing-fonts-checkbox'].checked = false;
  missingEnv.elements['missing-fonts-checkbox'].handlers.change();
  assert.match(missingEnv.elements['missing-fonts-info'].textContent,/1 text nodes with missing fonts.*native text enabled/);
  missingEnv.elements['start-btn'].handlers.click();
  await new Promise(resolve => setImmediate(resolve));
  const missingOff = JSON.parse(missingEnv.messages.at(-1).data);
  assert.equal(missingOff._exportOptions.rasterizeMissingFonts,false);
  assert.equal(missingOff._exportPlan[missingFont.id].renderMode,'native');
  assert.equal(missingOff.nodes[missingFrame.id].document.children[0].hasMissingFont,true);
  assert.ok(!missingOff._exportedImages[missingFont.id]);
  missingFont.exportAsync = async () => {throw Error('required missing-font PNG failure');};
  await missingEnv.request({exportOptions:{rasterizeMissingFonts:true}});
  assert.equal(missingEnv.messages.at(-1).type,'error');
  assert.match(missingEnv.messages.at(-1).message,/required missing-font PNG failure/);
  await missingEnv.request({exportOptions:{rasterizeMissingFonts:false}});
  assert.equal(missingEnv.messages.at(-1).type,'export-complete');
  const coveredMissing = missingFontText('Covered missing font',true);
  const coveredMissingParent = node('GROUP',{fills:[{type:'IMAGE'}],children:[coveredMissing]});
  const coveredMissingEnv = environment(node('FRAME',{children:[coveredMissingParent]}));
  await coveredMissingEnv.request();
  const coveredMissingOutput = JSON.parse(coveredMissingEnv.messages.at(-1).data);
  assert.deepEqual(coveredMissingOutput._exportPlan[coveredMissing.id],{
    classification:'text',renderMode:'skip',reason:'covered-by-raster-ancestor',
  });
  assert.ok(!coveredMissingOutput._exportedImages[coveredMissing.id]);

  // Frame IDs disambiguate identical names/dimensions, and diagnostics locate concrete source nodes.
  const sameNameA = node('FRAME',{name:'Duplicate frame'});
  const sameNameB = node('FRAME',{name:'Duplicate frame'});
  const duplicateEnv = environment(sameNameA,[sameNameA,sameNameB]);
  const pickerLabels = duplicateEnv.elements['frame-select'].options.map(option => option.textContent);
  assert.equal(new Set(pickerLabels).size,2);
  assert.ok(pickerLabels[0].startsWith(`[${sameNameA.id}] Duplicate frame (`));
  assert.ok(pickerLabels[1].startsWith(`[${sameNameB.id}] Duplicate frame (`));
  assert.deepEqual(duplicateEnv.elements['frame-select'].options.map(option => option.value),[sameNameA.id,sameNameB.id]);
  const diagnosticTexts = Array.from({length:7},(_,index) => {
    const text = missingFontText(`Diagnostic text ${index}`,true);
    text.name = `Source label ${index}`;
    text.getStyledTextSegments = () => [{start:0,end:text.characters.length,characters:text.characters,
      ...firstTextStyle,textDecoration:'UNDERLINE'}];
    return text;
  });
  const diagnosticEnv = environment(node('FRAME',{children:diagnosticTexts}));
  const diagnosticFrame = diagnosticEnv.messages.find(message => message.type === 'frame-list').frames[0];
  assert.equal(diagnosticFrame.counts.missingFonts,7);
  assert.equal(diagnosticFrame.counts.unsupportedStyles,7);
  const diagnosticWarnings = diagnosticFrame.warnings.join('\n');
  for (const text of diagnosticTexts.slice(0,5)) {
    assert.ok(diagnosticWarnings.includes(`[${text.id}] ${text.name}: missing-font:`));
    assert.ok(diagnosticWarnings.includes(`[${text.id}] ${text.name}: unsupported-text-style: text-decoration`));
  }
  assert.ok(!diagnosticWarnings.includes(`[${diagnosticTexts[5].id}]`));
  assert.match(diagnosticWarnings,/2 more text nodes have missing fonts/);
  assert.match(diagnosticWarnings,/2 more style features need geometry fallback or native style approximation/);
  assert.match(diagnosticWarnings,/Native text proceeds with Android font fallback.*optional font map can improve appearance.*not required to export/);
  assert.match(fs.readFileSync(path.join(root,'figma-plugin/src/ui.html'),'utf8'),/editable native text with Android font fallback.*optional font map can improve appearance.*matching fonts are not required/);
  assert.match(diagnosticWarnings,/Roboto \/ Semi Bold/);
  assert.match(diagnosticWarnings,/does not select replacement fonts/);
  assert.match(diagnosticEnv.elements.warnings.textContent,/Source label 0: missing-font:/);

  const flowSettings = {layoutWrap:'NO_WRAP',layoutSizingHorizontal:'FIXED',layoutSizingVertical:'FIXED',
    primaryAxisSizingMode:'FIXED',counterAxisSizingMode:'FIXED',primaryAxisAlignItems:'MIN',counterAxisAlignItems:'MIN',
    paddingLeft:0,paddingRight:0,paddingTop:0,paddingBottom:0,itemSpacing:8};
  const fillBoxes = [node('RECTANGLE',{fills:[solid],layoutSizingHorizontal:'FILL'}),
    node('RECTANGLE',{fills:[solid],layoutSizingHorizontal:'FILL'})];
  const flowRow = node('FRAME',{...flowSettings,layoutMode:'HORIZONTAL',width:320,height:30,
    layoutSizingHorizontal:'FILL',children:fillBoxes});
  const flowRoot = node('FRAME',{...flowSettings,layoutMode:'VERTICAL',width:360,height:800,children:[flowRow]});
  const flowEnv = environment(flowRoot);
  assert.equal(flowEnv.plugin.classifyNode(flowRow),'image_group','Legacy classification remains unchanged');
  await flowEnv.request();
  const flowOutput = JSON.parse(flowEnv.messages.at(-1).data);
  assert.deepEqual(flowOutput._exportPlan[flowRow.id],{classification:'container',renderMode:'native'});
  assert.ok(!flowOutput._exportedImages[flowRow.id]);
  for (const box of fillBoxes) assert.deepEqual(flowOutput._exportPlan[box.id],{classification:'background',renderMode:'native'});
  // Non-flow structural wrappers must not hide descendant flow; vector leaves still own PNGs.
  const flowVector = node('VECTOR',{fills:[solid]});
  const vectorRow = node('FRAME',{...flowSettings,layoutMode:'HORIZONTAL',children:[flowVector]});
  const wrapper = node('GROUP',{children:[vectorRow]});
  const wrappedFlow = environment(node('FRAME',{children:[wrapper]}));
  await wrappedFlow.request();
  const wrappedOutput = JSON.parse(wrappedFlow.messages.at(-1).data);
  assert.deepEqual(wrappedOutput._exportPlan[wrapper.id],{classification:'container',renderMode:'native'});
  assert.deepEqual(wrappedOutput._exportPlan[vectorRow.id],{classification:'container',renderMode:'native'});
  assert.equal(wrappedOutput._exportPlan[flowVector.id].renderMode,'raster');
  assert.ok(wrappedOutput._exportedImages[flowVector.id]);
  assert.ok(!wrappedOutput._exportedImages[wrapper.id]);
  // Actual unsupported container paint keeps an explicit required raster fallback.
  vectorRow.fills = [{type:'IMAGE'}];
  await wrappedFlow.request();
  const paintedOutput = JSON.parse(wrappedFlow.messages.at(-1).data);
  assert.equal(paintedOutput._exportPlan[vectorRow.id].renderMode,'raster');
  assert.equal(paintedOutput._exportPlan[vectorRow.id].reason,'unsupported-flow-container-style: image-fill');
  assert.equal(paintedOutput._exportPlan[flowVector.id].renderMode,'skip');
  assert.ok(paintedOutput._exportedImages[vectorRow.id]);

  // Dynamic-page-safe component lookup preserves identity/properties without deprecated getters.
  let mainCalls = 0;
  const component = node('COMPONENT',{key:'stable-component-key'});
  const componentInstance = node('INSTANCE',{componentProperties:{Label:{type:'TEXT',value:'Example'}},
    variantProperties:{State:'Active'}, getMainComponentAsync:async () => {mainCalls++; return component;},
  });
  Object.defineProperty(componentInstance,'mainComponent',{get(){throw Error('Deprecated getter must not be read');}});
  const componentFrame = node('FRAME',{children:[componentInstance]});
  const componentEnv = environment(componentFrame);
  // Explicitly selected nested instances can also be exported independently in the same batch.
  componentEnv.figma.currentPage.selection = [componentFrame,componentInstance];
  await componentEnv.request({frameIds:[componentFrame.id,componentInstance.id]});
  const componentOutput = JSON.parse(componentEnv.messages.at(-1).data);
  const instanceDoc = componentOutput.frames[0].nodes[componentFrame.id].document.children[0];
  assert.equal(instanceDoc.componentId,component.id); assert.equal(instanceDoc.componentKey,component.key);
  assert.deepEqual(instanceDoc.componentProperties,componentInstance.componentProperties);
  assert.deepEqual(instanceDoc.variantProperties,componentInstance.variantProperties);
  assert.equal(componentOutput.frames[1].nodes[componentInstance.id].document.componentKey,component.key);
  assert.equal(mainCalls,1,'Overlapping frame exports reuse request-scoped instance resolution');
  assert.equal(componentEnv.plugin.serializeAndCollect(component,0,[]).serialized.componentKey,component.key);

  let activeLookups = 0, maximumLookups = 0;
  const manyInstances = Array.from({length:7},() => node('INSTANCE',{getMainComponentAsync:async () => {
    activeLookups++; maximumLookups = Math.max(maximumLookups,activeLookups);
    await new Promise(resolve => setImmediate(resolve)); activeLookups--; return component;
  }}));
  const concurrent = environment(node('FRAME',{children:manyInstances}));
  await concurrent.request();
  assert.equal(concurrent.messages.at(-1).type,'export-complete');
  assert.equal(maximumLookups,5,'Component API lookups stay bounded');
  for (const getMainComponentAsync of [async () => null,async () => ({id:component.id,key:''}),async () => {throw Error('remote unavailable');}]) {
    const unavailableInstance = node('INSTANCE',{getMainComponentAsync});
    const unavailable = environment(node('FRAME',{children:[unavailableInstance]}));
    await unavailable.request();
    assert.equal(unavailable.messages.at(-1).type,'export-complete');
    const output = JSON.parse(unavailable.messages.at(-1).data);
    assert.match(output._exportWarnings.join(' '),/Component metadata unavailable/);
    assert.match(output._exportWarnings.join(' '),/Explicit nodeId\/name mappings remain available/);
    assert.ok(output.nodes[unavailable.figma.currentPage.selection[0].id].document.children[0].componentMetadataWarning);
  }

  // Real Figma component sets can have internal errors while their geometry/PNG stays usable.
  for (const property of ['componentProperties','variantProperties','componentPropertyDefinitions',
    'componentPropertyReferences','componentId','componentKey','boundVariables','layoutSizingHorizontal']) {
    const goodAsset = node('VECTOR',{fills:[solid]});
    const brokenMetadataInstance = node('INSTANCE',{children:[goodAsset],getMainComponentAsync:async () => component});
    Object.defineProperty(brokenMetadataInstance,property,{get(){
      throw Error(`in get_${property}: Component set for node has existing errors`);
    }});
    const metadataFrame = node('FRAME',{children:[brokenMetadataInstance]});
    const e = environment(metadataFrame);
    await e.request();
    assert.equal(e.messages.at(-1).type,'export-complete',`${property}: ${e.elements.status.textContent}`);
    const output = JSON.parse(e.messages.at(-1).data);
    const exportedInstance = output.nodes[metadataFrame.id].document.children[0];
    assert.deepEqual(exportedInstance.localSize,{width:40,height:20});
    assert.deepEqual(exportedInstance.absoluteTransform,brokenMetadataInstance.absoluteTransform);
    assert.ok(output._exportedImages[brokenMetadataInstance.id]);
    assert.ok(output._assetManifest[brokenMetadataInstance.id]);
    assert.equal(exportedInstance.componentId,component.id);
    assert.equal(exportedInstance.componentKey,component.key);
    assert.equal(exportedInstance.exportMetadataWarnings.length,1);
    assert.ok(exportedInstance.exportMetadataWarnings[0].includes(`property ${property}:`));
    assert.ok(output._exportWarnings.some(warning => warning.includes(brokenMetadataInstance.id) && warning.includes(property)));
    assert.equal(e.elements.status.textContent,'Export complete with 1 warning.');
    assert.equal(e.elements.actions.style.display,'block');
    assert.equal(e.elements['export-warning-details'].hidden,false);
    assert.equal(e.elements['export-warning-details'].open,false);
    assert.equal(e.elements['export-warnings'].textContent,output._exportWarnings.join('\n'));
  }
  for (const type of ['COMPONENT','COMPONENT_SET']) {
    const brokenKey = node(type,{fills:[solid]});
    Object.defineProperty(brokenKey,'key',{get(){throw Error('remote key unavailable');}});
    const frame = node('FRAME',{children:[brokenKey]});
    const e = environment(frame);
    await e.request();
    assert.equal(e.messages.at(-1).type,'export-complete');
    const output = JSON.parse(e.messages.at(-1).data);
    assert.ok(output._exportWarnings.some(warning => warning.includes('property key: Error: remote key unavailable')));
    assert.deepEqual(output.nodes[frame.id].document.children[0].localSize,{width:40,height:20});
  }

  // Read-only page discovery includes group descendants and stops at eligible frames.
  const nestedFrame = node('FRAME');
  const firstFrame = node('FRAME',{name:'First',children:[nestedFrame]});
  const secondFrame = node('COMPONENT',{name:'Second'});
  const thirdFrame = node('INSTANCE',{name:'Third'});
  const groupOfFrames = node('GROUP',{children:[secondFrame,thirdFrame]});
  const batch = environment(firstFrame,[firstFrame,groupOfFrames]);
  const listed = batch.messages.find(message => message.type === 'frame-list');
  assert.deepEqual(plain(listed.frames.map(frame => frame.id)),[firstFrame.id,secondFrame.id,thirdFrame.id]);
  assert.deepEqual(plain(listed.selectedIds),[firstFrame.id]);
  await batch.request({frameIds:[firstFrame.id,secondFrame.id,thirdFrame.id],requestId:'batch-3'});
  const batchOutput = JSON.parse(batch.messages.at(-1).data);
  assert.equal(batchOutput._exportBatch.schemaVersion,1); assert.equal(batchOutput.frames.length,3);
  assert.equal(batchOutput._exportOptions.rasterizeMissingFonts,false);
  assert.ok(batchOutput.frames.every(frame => frame._exportOptions.rasterizeMissingFonts === false));
  assert.deepEqual(batchOutput.frames.map(frame => Object.keys(frame.nodes)[0]),[firstFrame.id,secondFrame.id,thirdFrame.id]);
  assert.equal(batch.messages.at(-1).requestId,'batch-3');
  thirdFrame.children = [node('VECTOR',{exportAsync:async () => {throw Error('batch asset failure');}})];
  const completedBeforeFailure = batch.messages.filter(message => message.type === 'export-complete').length;
  await batch.request({frameIds:[firstFrame.id,secondFrame.id,thirdFrame.id],requestId:'batch-failure'});
  assert.equal(batch.messages.at(-1).type,'error');
  assert.match(batch.messages.at(-1).message,/batch asset failure/);
  assert.equal(batch.messages.filter(message => message.type === 'export-complete').length,completedBeforeFailure);
  thirdFrame.children = [];
  await batch.request({frameIds:[firstFrame.id,secondFrame.id,thirdFrame.id],requestId:'batch-retry'});

  batch.elements['download-btn'].handlers.click(); assert.equal(batch.downloads.at(-1).name,'frames.json');
  // Actual UI click may select every listed frame and re-export after completion.
  for (const option of batch.elements['frame-select'].options) option.selected = true;
  batch.elements['start-btn'].handlers.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(batch.elements['frame-select'].disabled,false);
  assert.equal(JSON.parse(batch.messages.at(-1).data).frames.length,3);

  // Large outputs use request-scoped chunks; stale and incomplete streams cannot become downloads.
  const navbar = node('INSTANCE',{name:'navbar',getMainComponentAsync:async () => component});
  for (const property of ['componentProperties','variantProperties']) {
    Object.defineProperty(navbar,property,{get(){
      throw Error(`in get_${property}: Component set for node has existing errors`);
    }});
  }
  const largeFrame = node('FRAME',{name:'Large',paddingTop:1,children:[navbar],
    componentProperties:{large:{value:'x'.repeat(1100000)}}});
  const large = environment(largeFrame);
  await large.request({requestId:'large-1'});
  assert.equal(large.messages.at(-1).type,'export-chunks-done');
  const chunkMessages = large.messages.filter(message => message.type === 'export-chunk');
  assert.equal(chunkMessages.length,2); assert.ok(chunkMessages.every(message => message.requestId === 'large-1'));
  assert.equal(large.elements.status.textContent,'Export complete with 2 warnings.');
  assert.equal(large.elements['export-warning-details'].hidden,false);
  large.elements['download-btn'].handlers.click();
  const largeOutput = JSON.parse(await large.downloads.at(-1).blob.text());
  assert.equal(largeOutput.nodes[largeFrame.id].document.componentProperties.large.value.length,1100000);
  assert.equal(large.elements['export-warnings'].textContent,largeOutput._exportWarnings.join('\n'));
  assert.ok(largeOutput._exportWarnings.every(warning => warning.includes('"navbar"') && warning.includes(navbar.id)));
  const deliver = msg => large.figma.ui.postMessage(msg);
  deliver({type:'export-started',requestId:'incomplete'});
  deliver({type:'export-chunk',requestId:'incomplete',index:0,total:2,chunk:'{'});
  deliver({type:'export-chunk',requestId:'large-1',index:1,total:2,chunk:'stale'});
  deliver({type:'export-chunks-done',requestId:'incomplete',total:2,frameName:'broken'});
  assert.match(large.elements.status.textContent,/Incomplete/);
  assert.equal(large.elements['start-btn'].disabled,false);
  deliver({type:'export-started',requestId:'invalid'});
  deliver({type:'export-chunk',requestId:'invalid',index:-1,total:2,chunk:'bad'});
  assert.match(large.elements.status.textContent,/Invalid/);
  assert.equal(large.elements['frame-select'].disabled,false);
  const invalidPng = environment(node('FRAME',{children:[node('VECTOR',{exportAsync:async () => new Uint8Array([1,2,3])})]}));
  await invalidPng.request(); assert.match(invalidPng.messages.at(-1).message,/invalid PNG header/);

  const optional = environment(node('FRAME',{exportAsync:async () => {throw Error('screenshot failed');}}));
  await optional.request();
  assert.equal(optional.messages.at(-1).type,'export-complete');
  assert.equal(optional.elements.status.textContent,'Export complete with 1 warning.');
  assert.match(optional.elements['export-warnings'].textContent,/screenshot failed/);
  assert.ok(JSON.parse(optional.messages.at(-1).data)._exportWarnings.length);
  optional.elements['export-warning-details'].open = true;
  optional.figma.currentPage.selection[0].exportAsync = async () => png;
  await optional.request();
  assert.equal(optional.elements.status.textContent,'Export complete!');
  assert.equal(optional.elements['export-warning-details'].hidden,true);
  assert.equal(optional.elements['export-warning-details'].open,false);
  assert.equal(optional.elements['export-warnings'].textContent,'');
  console.log('PASS: Figma exporter and download UI regressions');
})().catch(error => {console.error(error);process.exitCode=1;});
