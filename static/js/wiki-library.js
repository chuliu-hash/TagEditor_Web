const wikiKey = name=>name.trim().replaceAll('_',' ').toLowerCase();
const wikiGroups = ()=>JSON.parse(localStorage.getItem(datasetKey('groups'))||'[]');
function favoriteTag() {
    const name = prompt('收藏分组','常用标签')?.trim(); if (!name) return;
    const groups = wikiGroups();
    let group = groups.find(g=>g.name===name);
    if (!group) {group={name,tags:[]}; groups.push(group);}
    if (!group.tags.includes(_detailState.tag)) group.tags.push(_detailState.tag);
    localStorage.setItem(datasetKey('groups'),JSON.stringify(groups));showNotification('已收藏至 '+name,'success');
}
function openFavorites() {
    const body=datasetDialog('收藏与分组 · '+(datasetName||'默认数据集'));
    const groups=wikiGroups();
    const draw=()=>{
        body.textContent=groups.length?'':'在标签详情点收藏，输入分组名即可新建分组。';
        for(const g of groups) {
            const row=document.createElement('div');row.textContent=g.name+'　';
            for(const tag of g.tags) {
                row.append(actionButton(tag,()=>{body.closest('dialog').close();showTagDetail(encodeURIComponent(tag));}));
                row.append(actionButton('×',()=>{
                    g.tags.splice(g.tags.indexOf(tag),1);if (!g.tags.length) groups.splice(groups.indexOf(g),1);
                    localStorage.setItem(datasetKey('groups'),JSON.stringify(groups));draw();
                }));
            }
            body.append(row);
        }
    };draw();
}
async function datasetMatches(tag) {
    const body=datasetDialog('数据集中的 '+tag);
    try {
        const {items}=await datasetJson('/catalog');
        const key=wikiKey(tag), counts=new Map(), matches=[], warnings=[];
        const pairs=[['solo','multiple girls'],['solo','multiple boys'],['day','night'],['indoors','outdoors'],['open eyes','closed eyes'],['no humans','1girl'],['no humans','1boy']];
        for(const [name,item] of Object.entries(items)) {
            const tags=new Set((item.tags || []).map(wikiKey));
            if (!tags.has(key)) continue;
            matches.push(name);
            for(const t of tags) if (t!==key) counts.set(t,(counts.get(t)||0)+1);
            for (const [a,b] of pairs) if (tags.has(a)&&tags.has(b)) warnings.push(name+'　'+a+' / '+b);
        }
        body.textContent='匹配 '+matches.length+' 张图片';
        body.append(actionButton('在编辑器筛选',()=>location.assign(datasetUrl('/tag_editor?tag='+encodeURIComponent(key)))));
        const cooc=document.createElement('div');cooc.textContent='常见共现　';
        for(const [other,n] of [...counts].sort((a,b)=>b[1]-a[1]).slice(0,20)) {
            cooc.append(actionButton(other+' × '+n,()=>{body.closest('dialog').close();showTagDetail(encodeURIComponent(other));}));
        }
        body.append(cooc);
        if (warnings.length) { const note=document.createElement('p');note.className='text-amber-700';note.textContent='建议核对　'+warnings.join('、');body.append(note); }
        for(const name of matches) {
            const item=actionButton(name,()=>location.assign(datasetUrl('/tag_editor#'+encodeURIComponent(name))));
            const img=new Image(108,108); img.className='object-contain h-28';img.loading='lazy';img.src=datasetUrl('/thumbnail/'+encodeURIComponent(name));
            item.prepend(img);body.append(item);
        }
    } catch (error) {body.textContent=error.message;}
}
async function missingTranslations() {
    const body=datasetDialog('补齐当前数据集的中文翻译');
    try {
        const data=await datasetJson('/tag_stats');
        const missing=data.stats.filter(item=>!item.translation);
        body.textContent='缺少翻译 '+missing.length+' 个。将通过已配置的模型逐项翻译主库标签，关闭窗口可停止后续请求。';
        if (!missing.length) return;
        const list=document.createElement('p');list.textContent=missing.map(x=>x.tag).join('、');
        const button=actionButton('开始翻译',async()=>{
            let done=0;const failures=[];
            for (const item of missing) {
                if (!body.isConnected) return;
                try {
                    const result=await datasetJson('/translate_single_tag',{tag:item.tag});
                    if(!result.cn_name) throw Error('没有生成中文名');done++;
                } catch (err) {failures.push(item.tag+' '+err.message);}
                list.textContent='成功 '+done+'　失败 '+failures.length+'　剩余 '+(missing.length-done-failures.length)+'　'+failures.join('、');
            }
            button.remove();
        });body.append(button,list);
    } catch(error) {body.textContent=error.message;}
}
