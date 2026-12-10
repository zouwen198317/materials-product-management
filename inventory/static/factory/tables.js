/* Factory tables: same-page editing, record scope, related-data creation. */
(() => {
'use strict';
const $ = (s, root=document) => root.querySelector(s);
const $$ = (s, root=document) => [...root.querySelectorAll(s)];
$$('[data-variant-confirm]').forEach(d=>{
  d.querySelector('[data-variant-close]').addEventListener('click',()=>d.close());
  d.showModal();
});
const node = (tag,text,cls) => {const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e;};
const csrf = () => $('[name=csrfmiddlewaretoken]')?.value || decodeURIComponent((document.cookie.match(/(?:^|; )factory_csrftoken=([^;]*)/) || document.cookie.match(/(?:^|; )csrftoken=([^;]*)/) || [,''])[1]);
const errorText = data => Object.entries(data.errors||{}).map(([key,errs]) => (key==='__all__'?'':key+'：')+(Array.isArray(errs)?errs.join('；'):errs)).join('\n') || data.message || '保存失败，请核对字段';
async function api(url, opts={}) {
  const response=await fetch(url,{credentials:'same-origin',...opts,headers:{'X-Requested-With':'XMLHttpRequest',...(opts.method==='POST'?{'X-CSRFToken':csrf()}:{}),...opts.headers}});
  let data;try{data=await response.json();}catch(_){throw new Error(response.status===403?'没有执行此操作的权限':'请求失败，请刷新登录状态后重试');}
  if(!response.ok){const e=new Error(errorText(data));e.data=data;throw e;}return data;
}
let catalogPromise;
function catalog(){return catalogPromise ||= api('/tables/catalog/');}
function dialog(title){
  const d=node('dialog',undefined,'jbr-dialog');
  const head=node('div',undefined,'jbr-dialog-header');head.append(node('h2',title));
  const close=node('button','关闭','btn btn-ghost');close.type='button';close.addEventListener('click',()=>d.close());head.append(close);
  d.append(head);document.body.append(d);d.addEventListener('close',()=>d.remove());d.showModal();return d;
}
function button(label,fn,cls='btn btn-ghost btn-sm') {const b=node('button',label,cls);b.type='button';b.addEventListener('click',fn);return b;}
function urlParams(url,params){const u=new URL(url,location.origin);Object.entries(params).forEach(([k,v])=>{if(v!==undefined&&v!==null)u.searchParams.set(k,v);});return u.pathname+u.search;}

async function openSimple(key,params={},options={}){
  const meta=(await catalog()).tables[key];if(!(params.id?meta?.write:meta?.can_add)){alert('没有新增或编辑该资料的权限');return;}
  if(meta.create){openDocument(meta.create,options.onSave);return;}
  const d=options.inlineContainer || dialog((params.id?'编辑':'＋新增')+' · '+meta.title);
  const host=node('form',undefined,'jbr-inline-editor');host.method='post';host.noValidate=true;
  const endpoint=urlParams(meta.form,params);
  const fields=node('div');const feedback=node('div',undefined,'msg error');feedback.hidden=true;feedback.role='alert';
  const actions=node('div',undefined,'jbr-toolbar');const save=node('button','保存','btn btn-primary');save.type='submit';actions.append(save);
  const cancel=button('取消',()=>options.inlineContainer?options.inlineContainer.replaceChildren():d.close());actions.append(cancel);
  host.append(feedback,fields,actions);d.append(host);
  const load=await api(endpoint);fields.innerHTML=load.html;enhanceSelectors(fields);
  if(load.reuse){
    const reuse=node('div',undefined,'jbr-toolbar reuse-toolbar');
    const trigger=node('button','从已有记录带入','btn btn-ghost btn-sm');trigger.type='button';
    trigger.dataset.recordReuse=load.reuse;
    if(load.reuse_scope)trigger.dataset.reuseScope=load.reuse_scope;
    const status=node('span',undefined,'muted');status.role='status';status.dataset.reuseStatus='';
    reuse.append(trigger,status);fields.before(reuse);
  }
  if(key==='plans'){
    const update=()=>{const task=$('[name=line_type]',fields)?.value==='task';['item','quantity','unit_price'].forEach(n=>{const f=$(`[name=${n}]`,fields);if(f){f.closest('.field').hidden=task;if(task)f.value='';}});};
    fields.addEventListener('change',e=>{if(e.target.name==='line_type')update();});update();
  }
  async function submit(variantToken){
    save.disabled=true;feedback.hidden=true;
    try{
      const body=new FormData(host);
      if(variantToken)body.set('variant_confirmation_token',variantToken);
      const data=await api(endpoint,{method:'POST',body});
      if(options.onSave)await options.onSave(data);
      if(options.inlineContainer)options.inlineContainer.replaceChildren();else d.close();
      document.dispatchEvent(new CustomEvent('jbr-saved',{detail:{key,id:data.id}}));
    }catch(err){
      const data=err.data;
      if(data?.html){fields.innerHTML=data.html;enhanceSelectors(fields);}
      feedback.textContent=err.message;feedback.hidden=false;
      if(data?.confirm_variant){
        const confirmation=dialog('确认同名档案');
        const list=node('ul');data.confirm_variant.labels.forEach(label=>list.append(node('li',label)));
        const back=button('取消，返回核对',()=>confirmation.close());
        confirmation.append(node('p',err.message),list,back,
          button('确认保存',()=>{confirmation.close();submit(data.confirm_variant.token);},'btn btn-primary'));
        back.focus();
      }
      if(data?.duplicate?.active){
        const use=button('选用已有资料：'+data.duplicate.label,async()=>{
          if(options.onSave)await options.onSave({...data.duplicate,ok:true});
          if(options.inlineContainer)options.inlineContainer.replaceChildren();else d.close();
        });feedback.append(node('br'),use);
      }
    }finally{save.disabled=false;}
  }
  host.addEventListener('submit',e=>{e.preventDefault();submit();});
  setTimeout(()=>$('input:not([type=hidden]),select,textarea',fields)?.focus(),0);
}

let documentDialog;
function openDocument(url,onSave){
  const u=new URL(url,location.origin);if(u.origin!==location.origin)throw new Error('单据来源无效');
  const d=dialog('单据填写');const f=node('iframe');f.name='factory-document';f.title='单据填写';u.searchParams.set('embedded','1');f.src=u.pathname+u.search;
  d.append(f);let submitted=false;
  const handler=e=>{
    if(e.origin!==location.origin||e.source!==f.contentWindow)return;
    if(e.data?.type==='jbr-document-submit')submitted=true;
    if(e.data?.type==='jbr-document-saved'&&submitted){if(onSave)onSave();document.dispatchEvent(new CustomEvent('jbr-saved'));d.close();}
  };
  window.addEventListener('message',handler);d.addEventListener('close',()=>window.removeEventListener('message',handler));documentDialog=d;
}
window.jbrOpenDocument=openDocument;

async function openItemConversion(link) {
  const d=dialog(link.textContent.trim());d.classList.add('jbr-conversion-dialog');
  const feedback=node('p',undefined,'msg error');feedback.role='alert';feedback.hidden=true;
  const host=node('div','正在加载…');d.append(feedback,host);
  const showError=err=>{feedback.textContent=err.message;feedback.hidden=false;};
  function display(html) {
    host.innerHTML=html;
    $('[data-conversion-back]',host)?.addEventListener('click',e=>{e.preventDefault();d.close();});
  }
  host.addEventListener('submit',async e=>{
    e.preventDefault();feedback.hidden=true;
    const submit=$('button[type=submit]',e.target);submit.disabled=true;
    try{
      const data=await api(link.href,{method:'POST',body:new FormData(e.target)});
      location.assign(data.url);
    }catch(err){
      if(err.data?.html)display(err.data.html);else showError(err);
      submit.disabled=false;
    }
  });
  try{display((await api(link.href)).html);}catch(err){host.replaceChildren();showError(err);}
}

async function enhanceSelectors(root=document){
  let meta;try{meta=await catalog();}catch(_){return;}
  $$('select',root).forEach(select=>{
    if(select.dataset.quickReady)return;
    const plain=select.name.replace(/^.*-\d+-/,'');
    let key=select.dataset.quickTable || meta.selectors[plain];
    if(!key||!meta.tables[key]?.can_add||meta.tables[key].create)return;
    if(select.disabled)return;
    select.dataset.quickReady='1';
    const wrap=node('span',undefined,'jbr-quick-row');select.before(wrap);wrap.append(select);
    const b=button(key==='issue-raw'?'＋新建原料':'＋新增',()=>openSimple(key,{}, {onSave:data=>{
      // Preserve every field in the parent document; only update this selection.
      const targets=key==='issue-raw'?$$('select[data-quick-table="issue-raw"]',select.form):[select];
      targets.forEach(target=>{
        let option=[...target.options].find(o=>String(o.value)===String(data.id));
        if(!option){option=new Option(data.stock==null?data.label:`${data.label} · 库存 ${data.stock} ${data.unit}`,data.id);target.add(option);}
        if(data.unit)option.dataset.unit=data.unit;
        if(data.material_specification != null)option.dataset.materialSpecification=data.material_specification;
        if(data.stock!=null)option.dataset.stock=data.stock;
      });
      select.value=String(data.id);select.dispatchEvent(new Event('change',{bubbles:true}));
    }}),'btn btn-ghost jbr-quick-add');
    b.setAttribute('aria-label','新增'+meta.tables[key].title);wrap.append(b);
  });
}

async function attachments(key,id){
  const d=dialog('本条记录的附件 / 凭证');const list=node('div');const form=node('form');form.enctype='multipart/form-data';
  const upload=node('input');upload.type='file';upload.name='attachment';form.append(upload,node('button','上传附件','btn btn-primary'));
  const error=node('p',undefined,'low');d.append(list,form,error);
  const endpoint=`/tables/${key}/${id}/attachments/`;
  function display(data){list.replaceChildren();data.files.forEach(a=>{const p=node('p');const link=node('a',a.name);link.href=a.url;p.append(link);list.append(p);});if(!data.files.length)list.append(node('p','暂无附件'));form.hidden=!data.can_upload;}
  display(await api(endpoint));
  form.addEventListener('submit',async e=>{e.preventDefault();try{display(await api(endpoint,{method:'POST',body:new FormData(form)}));upload.value='';error.textContent='';}catch(err){error.textContent=err.message;}});
}
function moneyValue(value){const amount=node('span',value==null||value===''?'—':`CNY ${value}`);if(value!=null&&value!==''){amount.dataset.cny=value;amount.className='jbr-money';}return amount;}
function totalsInto(target,totals){target.replaceChildren();Object.values(totals).forEach(t=>{const chip=node('span',`${t.label}：`,'jbr-total-chip');chip.append(t.money?moneyValue(t.value):String(t.value));if(t.missing)chip.append(`（缺值 ${t.missing} 条，合计不完整）`);target.append(chip);});if(!Object.keys(totals).length)target.textContent='无可加总数值';}
const stockNumbers=new Set(['stock','valid_in','valid_out','production_in','production_out','sample_net','adjustments','average_price','inventory_value']);
function renderStockColumnTotals(foot,data){
  foot.replaceChildren();
  foot.hidden=!data.rows.length;
  if(foot.hidden)return;
  const summaries=[['本页小计',data.page_totals,data.rows.length],['筛选合计',data.totals,data.count]];
  for(const [title,totals,count] of summaries){
    // Each type/unit gets one row. Numeric cells contain only the totals for that row.
    const buckets=Object.keys(totals).filter(key=>key.startsWith('stock:')).map(key=>key.slice(6));
    (buckets.length?buckets:['']).forEach((bucket,index)=>{
      const row=node('tr',undefined,index===0?'jbr-stock-total-start':'');
      const label=node('th',index===0?title:'','jbr-stock-total-title');
      label.scope='row';label.colSpan=2;row.append(label);
      const separator=bucket.indexOf(':');
      data.columns.slice(2).forEach(column=>{
        const cell=node('td',undefined,stockNumbers.has(column.key)?'jbr-stock-number':'');
        cell.dataset.label=column.label;
        const total=bucket?totals[`${column.key}:${bucket}`]:(index===0?totals[column.key]:undefined);
        if(column.key==='kind'&&bucket)cell.textContent=bucket.slice(0,separator);
        else if(column.key==='unit'&&bucket)cell.textContent=bucket.slice(separator+1);
        else if(column.key==='inventory_value'&&index===0){
          const estimate=totals.inventory_value;
          if(estimate){
            cell.dataset.label='库存估值合计';
            cell.append(moneyValue(estimate.missing===count?null:estimate.value));
            if(estimate.missing){
              const marker=node('sup','*','jbr-stock-total-missing');
              marker.title=`缺值 ${estimate.missing} 条，合计不完整`;
              marker.setAttribute('aria-label',marker.title);
              cell.append(marker);
            }
          }
        }else if(total)cell.textContent=total.value;
        row.append(cell);
      });
      row.append(node('td'));
      foot.append(row);
    });
  }
}

function setupTable(root){
  const key=root.dataset.key;const form=$('#jbr-filters');const rowsNode=$('#jbr-rows');const selection=new Set();let allSelected=false;let data;let firstLoad=true;
  const stockFoot=$('#jbr-stock-column-totals',root);
  let query=new URLSearchParams(location.search);query.delete('format');query.delete('ids');
  const stockKind=key==='stock'?form.elements.namedItem('kind'):null;
  if(stockKind){if(stockKind.value)query.set('kind',stockKind.value);else query.delete('kind');}
  [...form.elements].forEach(e=>{if(e.name&&query.has(e.name))e.value=query.get(e.name);});
  const error=$('#jbr-error');
  function setError(e){error.textContent=e?.message||'';error.hidden=!e;}
  function refreshRange(){
    $('#jbr-range').textContent=allSelected?`范围：全部筛选结果 ${data?.count||0} 条`:selection.size?`范围：本页勾选 ${selection.size} 条`:'范围：全部筛选结果';
    const pageAll=$('#jbr-page-all');if(pageAll){pageAll.checked=data?.rows.length>0&&data.rows.every(r=>selection.has(r.id));pageAll.indeterminate=selection.size>0&&!pageAll.checked;}
    const all=$('#jbr-all-results');if(all)all.checked=allSelected;
  }
  async function load(){
    setError(null);selection.clear();allSelected=false;rowsNode.replaceChildren(node('tr'));
    if(stockFoot)stockFoot.hidden=true;
    try{
      const initial=$('#jbr-initial-data');
      if(firstLoad && initial){data=JSON.parse(initial.textContent);if(!data?.ok)data=await api(root.dataset.api+'?'+query);}
      else data=await api(root.dataset.api+'?'+query);
      firstLoad=false;rowsNode.replaceChildren();
      const cols=data.columns.length+1+($('#jbr-page-all')?1:0);
      if(stockFoot)data.columns.forEach((column,i)=>{
        stockFoot.parentElement.tHead.rows[0].cells[i].classList.toggle('jbr-stock-number',stockNumbers.has(column.key));
      });
      if(!data.rows.length){const tr=node('tr');const td=node('td',$('#jbr-new')?'暂无记录，可点击上方「＋新增」':'没有符合条件的记录');td.colSpan=cols;tr.append(td);rowsNode.append(tr);}
      data.rows.forEach(row=>{
        const tr=node('tr');
        if($('#jbr-page-all')){const td=node('td');td.dataset.label='选择';const cb=node('input');cb.type='checkbox';cb.setAttribute('aria-label','选择记录 '+row.id);cb.dataset.rowId=row.id;cb.addEventListener('change',()=>{cb.checked?selection.add(row.id):selection.delete(row.id);allSelected=false;refreshRange();});td.append(cb);tr.append(td);}
        row.cells.forEach((value, i) => {
          const column = data.columns[i];
          const td = node('td', undefined, stockFoot && stockNumbers.has(column.key) ? 'jbr-stock-number' : '');
          td.dataset.label = column.label;
          if (['material_names', 'material_specs'].includes(column.key) && value) {
            String(value).split('\n').forEach(text => {
              const line = node('span', text, 'jbr-material-line');
              line.title = text;
              td.append(line);
            });
          } else {
            td.append(column.money ? moneyValue(value) : String(value ?? '—') || '—');
          }
          tr.append(td);
        });
        const actions=node('td');actions.dataset.label='操作';const bar=node('div',undefined,'jbr-actions');
        if(row.lines?.length)bar.append(button(row.lines.some(l=>l.show_price)?'明细 / 单价':'物料明细',()=>{
          let detail=tr.nextElementSibling;
          if(detail?.dataset.linesFor===String(row.id)){detail.remove();return;}
          detail=node('tr');detail.dataset.linesFor=row.id;const td=node('td');td.colSpan=cols;
          const t=node('table',undefined,'jbr-responsive-table');const head=node('thead');const hr=node('tr');
          const money = row.lines.some(line => line.show_price);
          const label = ['orders', 'quotations', 'deliveries'].includes(key) ? '产品' : '物料';
          const labels = [label + '编码', label + '名称', label + '规格', '数量', '单位', ...(money ? ['单价', '行金额'] : []), '备注'];
          labels.forEach(label=>hr.append(node('th',label)));head.append(hr);t.append(head);const body=node('tbody');
          row.lines.forEach(line=>{const r=node('tr');const values=[line.code,line.name,line.specification,line.quantity,line.unit,...(money?[line.price,line.amount]:[]),line.remark];values.forEach((v,i)=>{const cell=node('td');cell.append(money&&(i===5||i===6)?moneyValue(v):String(v || v === 0 ? v : '—'));cell.dataset.label=labels[i];r.append(cell);});body.append(r);});
          if (key === 'deliveries') td.append(node('p', '收货客户：' + row.values.customer));
          t.append(body);td.append(t);detail.append(td);tr.after(detail);
        }));
        if(row.detail){const a=node('a','详情','btn btn-ghost btn-sm');a.href=row.detail;bar.append(a);}
        for(const link of row.links||[]){const a=node('a',link.label,'btn btn-ghost btn-sm');a.href=link.url;bar.append(a);}
        if(row.conversion){const a=node('a',row.conversion.label,'btn btn-ghost btn-sm');a.href=row.conversion.url;a.dataset.itemConversion='';bar.append(a);}
        if(row.edit)bar.append(button('编辑',async()=>{
          const meta=(await catalog()).tables[key];
          if(meta.create){
            const detailRoutes={inbound:'/procurement/inbound/',issues:'/issue/',deliveries:'/sales/deliveries/',orders:'/sales/orders/',assemblies:'/production/assemblies/'};
            const url=detailRoutes[key]+row.id+(key==='orders'?'/':'/edit/');openDocument(url,load);
          }else{const host=node('tr');const td=node('td');td.colSpan=cols;host.append(td);tr.after(host);openSimple(key,{id:row.id,...Object.fromEntries(query)},{inlineContainer:td,onSave:load}).catch(setError);}
        }));
        if(row.delete)bar.append(button(key==='audit'?'删除':'删除 / 作废',()=>runAction('delete','',[row.id]),'btn btn-danger btn-sm'));
        if(row.inbound_url)bar.append(button('＋其他入库',()=>openDocument(row.inbound_url)));
        if(key!=='ledger'&&key!=='audit')bar.append(button('附件',()=>attachments(key,row.id).catch(setError)));
        if(key==='orders')bar.append(button('转送货',()=>openDocument('/sales/deliveries/new/?customer_order='+row.id,load)));
        actions.append(bar);tr.append(actions);rowsNode.append(tr);
      });
      totalsInto($('#jbr-page-totals'),data.page_totals);totalsInto($('#jbr-all-totals'),data.totals);
      if(stockFoot)renderStockColumnTotals(stockFoot,data);
      const groups=$('#jbr-groups');groups.replaceChildren();
      data.groups.forEach(g=>{const box=node('div');box.append(node('strong',g.label+' · '+g.count+' 条'));const t=node('div');totalsInto(t,g.totals);box.append(t);groups.append(box);});
      const nav=$('#jbr-pagination');nav.replaceChildren();nav.append(node('span',`共 ${data.count} 条 · 第 ${data.page}/${data.pages} 页`));
      if(data.page>1)nav.append(button('上一页',()=>{query.set('page',data.page-1);load();}));
      if(data.page<data.pages)nav.append(button('下一页',()=>{query.set('page',data.page+1);load();}));
      refreshRange();history.replaceState(null,'',location.pathname+(query.size?'?'+query:''));
    }catch(e){setError(e);rowsNode.replaceChildren();}
  }
  form.addEventListener('submit',e=>{
    e.preventDefault();
    const record=query.get('record');
    query=new URLSearchParams(new FormData(form));
    if(record)query.set('record',record);
    query.delete('page');
    if(stockKind&&!stockKind.value)query.delete('kind');
    load();
  });
  $('#jbr-reset')?.addEventListener('click',()=>{form.reset();query=new URLSearchParams();load();});
  $('#jbr-new')?.addEventListener('click',()=>{
    if(root.dataset.create)openDocument(root.dataset.create,load);
    else{const tr=node('tr');const td=node('td');td.colSpan=30;tr.append(td);rowsNode.prepend(tr);openSimple(key,Object.fromEntries(query),{inlineContainer:td,onSave:load}).catch(setError);}
  });
  $('#jbr-page-all')?.addEventListener('change',e=>{selection.clear();allSelected=false;$$('[data-row-id]',rowsNode).forEach(cb=>{cb.checked=e.target.checked;if(cb.checked)selection.add(Number(cb.dataset.rowId));});refreshRange();});
  $('#jbr-all-results')?.addEventListener('change',e=>{allSelected=e.target.checked;selection.clear();$$('[data-row-id]',rowsNode).forEach(cb=>cb.checked=allSelected);refreshRange();});
  async function runAction(action,field='',ids=null){
    const payload={action,field,scope:ids?'selected':allSelected?'all':'selected',ids:ids||[...selection]};
    try{
      const endpoint=`/tables/${key}/action/?${query}`;const opts={method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)};
      const preview=await api(endpoint,opts);
      if(!confirm(`${action==='zero'?'清零':key==='audit'?'删除':'删除 / 作废'}\n范围：${preview.scope}\n影响：${preview.count} 条\n${preview.impact}\n确认执行？`))return;
      payload.token=preview.token;await api(endpoint,{...opts,body:JSON.stringify(payload)});await load();
    }catch(e){setError(e);}
  }
  $('#jbr-delete')?.addEventListener('click',()=>runAction('delete'));
  $$('.jbr-zero').forEach(b=>b.addEventListener('click',()=>runAction('zero',b.dataset.field)));
  function exportUrl(fmt){const p=new URLSearchParams(query);p.set('format',fmt);p.delete('page');if(selection.size&&!allSelected)p.set('ids',[...selection].join(','));return root.dataset.api+'?'+p;}
  $('#jbr-export').addEventListener('click',()=>{location.href=exportUrl('xlsx');});
  $('#jbr-print').addEventListener('click',()=>window.open(exportUrl('print'),'_blank','noopener'));
  $('#jbr-pricing')?.addEventListener('click',async()=>{
    const d=dialog('价格与估算成本设置');const f=node('form');const fields=node('div');fields.innerHTML=(await api('/tables/settings/prices/')).html;
    f.append(fields,node('button','保存设置','btn btn-primary'));d.append(f);
    f.addEventListener('submit',async e=>{e.preventDefault();try{await api('/tables/settings/prices/',{method:'POST',body:new FormData(f)});d.close();load();}catch(err){if(err.data?.html)fields.innerHTML=err.data.html;else alert(err.message);}});
  });
  document.addEventListener('jbr-saved',()=>load());load();
}

function lineUnits(root=document){
  $$('tbody.lines-body select',root).forEach(select=>{
    if(!select.name.match(/-(item|component|product)$/))return;
    let span=select.closest('td')?.querySelector('.jbr-line-unit');
    if(!span){span=node('span',undefined,'jbr-line-unit');select.closest('td')?.append(span);}
    if(span){const text='单位：'+(select.selectedOptions[0]?.dataset.unit||'—');if(span.textContent!==text)span.textContent=text;}
    const specification = select.closest('tr')?.querySelector('[data-material-spec], [data-inbound-spec]');
    if (specification) {
      const text = select.selectedOptions[0]?.dataset.materialSpecification || '—';
      if (specification.textContent !== text) specification.textContent = text;
    }
  });
}
function deliveryCustomers() {
  $$('form[data-delivery-form]').forEach(form => {
    const field = form.elements.customer;
    const name = field?.value ? field.selectedOptions[0]?.textContent.trim() : '尚未选择';
    $$('[data-delivery-customer]', form).forEach(cell => {
      if (cell.textContent !== name) cell.textContent = name;
    });
  });
}
function setupCompactFilters() {
  for (const controls of $$('.jbr-advanced-fields')) {
    const form = controls.closest('form');
    const toggle = form?.querySelector('.jbr-filter-toggle');
    if (!toggle) continue;

    function setExpanded(expanded) {
      controls.classList.toggle('is-open', expanded);
      toggle.setAttribute('aria-expanded', String(expanded));
      toggle.textContent = expanded ? '收起筛选' : '更多筛选';
    }
    const query = new URLSearchParams(location.search);
    const hasActiveFilter = $$('input[name], select[name]', controls).some(field =>
      query.has(field.name) && field.value && (field.name !== 'page_size' || field.value !== '20')
    );
    setExpanded(Boolean(hasActiveFilter || controls.querySelector('.errorlist')));
    form.dataset.compactFilter = '';
    toggle.addEventListener('click', () => setExpanded(!controls.classList.contains('is-open')));
  }
}
function compactRecordTable(table){
  if (table.matches('.lines-table') || table.closest('dialog, td')) return false;
  if (table.closest('form') && !table.hasAttribute('data-compact-list')) return false;
  table.classList.add('jbr-compact-records');
  const parent=table.parentElement;
  if(!parent.matches('.jbr-scroll,.jbr-auto-scroll,.po-scroll,.sr-grid') && !/auto|scroll/.test(getComputedStyle(parent).overflowX)){
    const scroll=node('div',undefined,'jbr-auto-scroll');table.before(scroll);scroll.append(table);
  }
  return true;
}
function compactCell(cell){
  if(cell.colSpan>1 || cell.querySelector('input,button,select,textarea,details,img,form,.act,.jbr-actions,.internal-row-actions,[data-cny]'))return;
  // CJK glyphs typically take about twice the space of ASCII letters.
  const units=text=>text.length+(text.match(/[^\x00-\x7f]/g)||[]).length;
  const value=cell.textContent.trim().replace(/\s+/g,' ');
  cell.classList.toggle('jbr-cell-long',units(value)>28);
}
function responsiveTables(root=document){
  $$('.wrap table',root).forEach(t=>{
    if(!t.tHead?.rows.length)return;
    const compact=t.classList.contains('jbr-compact-records')||(!t.dataset.compactChecked&&compactRecordTable(t));
    t.dataset.compactChecked='1';
    const labels=[...t.tHead.rows[t.tHead.rows.length-1].cells].map(c=>c.textContent.trim());
    t.classList.add('jbr-responsive-table');
    for(const body of t.tBodies)for(const row of body.rows){
      if(row.dataset.jbrCellsReady)continue;
      for(const [i,c] of [...row.cells].entries()){
        if(!c.dataset.label)c.dataset.label=labels[i]||'';
        if(compact)compactCell(c);
      }
      row.dataset.jbrCellsReady='1';
    }
  });
}
function addPlanSections(){
  if(document.querySelector('[data-plan-container]'))return;
  let match=location.pathname.match(/^\/projects\/(\d+)\/$/);let parent=match?['project',match[1]]:null;
  match=location.pathname.match(/^\/production\/products\/(\d+)\/$/);if(match)parent=['product',match[1]];
  match=location.pathname.match(/^\/sales\/orders\/(\d+)\/$/);if(match)parent=['customer_order',match[1]];
  if(!parent)return;
  const section=node('section',undefined,'card jbr-plan-block');section.dataset.planContainer='1';
  section.append(node('h2','计划物料 / 事项（保存不扣库存）'));
  const actions=node('div',undefined,'jbr-toolbar');
  [['material','＋添加物料'],['task','＋添加事项']].forEach(([type,label])=>actions.append(button(label,()=>openSimple('plans',{[parent[0]]:parent[1],line_type:type},{onSave:()=>frame.contentWindow.location.reload()}).catch(e=>alert(e.message)))));
  const link=node('a','展开查询、编辑、导出和打印','btn btn-ghost');link.href=`/tables/plans/?${parent[0]}=${parent[1]}`;actions.append(link);
  if(parent[0]==='project'){actions.append(button('按计划领料',()=>openDocument(`/issue/new/?project=${parent[1]}&from_plan=1`)));}
  const frame=node('iframe');frame.title='计划物料与事项';frame.src=link.href+'&embedded=1';section.append(actions,frame);$('.wrap')?.append(section);
}

function embeddedMode(){
  if(window===window.parent)return;
  document.body.classList.add('jbr-embedded');
  if(window.name==='factory-document'){
    document.addEventListener('submit',()=>window.parent.postMessage({type:'jbr-document-submit'},location.origin));
    if($('.msg.success')&&!$('.msg.error,.errorlist'))window.parent.postMessage({type:'jbr-document-saved'},location.origin);
  }
}
function setupMobileMenu() {
  const sidebar = $('.sidebar');
  const allModules = sidebar?.querySelector('.all-modules-btn:not(.suggestions-link)');
  if (!allModules) return;

  const toggle = node('button', '菜单', 'jbr-menu-toggle');
  toggle.type = 'button';
  toggle.setAttribute('aria-expanded', 'false');
  toggle.addEventListener('click', () => {
    const open = sidebar.toggleAttribute('data-mobile-open');
    toggle.setAttribute('aria-expanded', String(open));
    toggle.textContent = open ? '收起菜单' : '菜单';
  });
  allModules.after(toggle);
  sidebar.classList.add('jbr-mobile-collapsible');
}
function mobileAndNavigation(){
  if(window!==window.parent)return;
  setupMobileMenu();
  const tools=$('.jbr-page-tools');if(!tools)return;const nav=node('nav',undefined,'jbr-nav-back');nav.setAttribute('aria-label','页面导航');
  nav.append(button('← 返回上一页',()=>{if(history.length>1)history.back();else location.href='/workspace/';}));
  const home=node('a','返回首页','btn btn-ghost btn-sm');home.href='/workspace/';nav.append(home);tools.prepend(nav);
}
function init(){
  embeddedMode();mobileAndNavigation();enhanceSelectors();responsiveTables();lineUnits();deliveryCustomers();addPlanSections();
  const table=$('#jbr-table');if(table)setupTable(table);
  setupCompactFilters();
  document.addEventListener('change',()=>{lineUnits();deliveryCustomers();});
  document.addEventListener('click',e=>{const b=e.target.closest('[data-document-url]');if(b){e.preventDefault();openDocument(b.dataset.documentUrl);}});
  document.addEventListener('click',e=>{const link=e.target.closest('[data-item-conversion]');if(link&&!e.ctrlKey&&!e.metaKey&&!e.shiftKey&&!e.altKey){e.preventDefault();openItemConversion(link);}});
  let scheduled=false;new MutationObserver(()=>{if(scheduled)return;scheduled=true;requestAnimationFrame(()=>{scheduled=false;enhanceSelectors();responsiveTables();lineUnits();deliveryCustomers();});}).observe(document.body,{childList:true,subtree:true});
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',init);else init();
})();
