const editById = id => document.getElementById(id);
const imageSelection = new Set();
let undoImages = [], redoImages = [], comparisonSource;
function imageScope() {
    const text = editById('image-filter').value.toLowerCase();
    switch (editById('image-scope').value) {
        case 'current': return allImages.slice(currentIndex,currentIndex+1);
        case 'selected': return allImages.filter(n=>imageSelection.has(n));
        case 'filtered': return allImages.filter(n=>n.toLowerCase().includes(text));
        default: return allImages.slice();
    }
}
function batchResize() {
    if (editorDirty) return showNotification('请先保存当前修改','warning');
    const images = imageScope();
    if (!images.length) return showNotification('请先选择图片','warning');
    const body = datasetDialog('等比缩放 · '+images.length+' 张图片');
    body.innerHTML = '<select class="border rounded p-2"><option value="long">长边像素</option><option value="short">短边像素</option><option value="pixels">总像素数</option></select> <input class="border rounded p-2" type="number" min="1" value="1024">';
    const mode = body.querySelector('select'), size = body.querySelector('input');
    mode.onchange = () => size.value = mode.value==='pixels'?1048576:1024;
    body.append(actionButton('备份并缩放',async()=>{
        const data = await datasetJson('/batch_resize',{images,mode:mode.value,size:size.valueAsNumber});
        alert('已缩放 '+data.updated+' 张图片\n'+data.failures.map(f=>f.item+' '+f.error).join('\n'));
        location.reload();
    }));
}
function imageSnapshot() {
    const img = editById('editor-img');
    const canvas = document.createElement('canvas');
    canvas.width=img.naturalWidth; canvas.height=img.naturalHeight;
    canvas.getContext('2d').drawImage(img,0,0);
    return canvas;
}
function rememberImage(compare=false) {
    const canvas = imageSnapshot();
    undoImages.push({url:canvas.toDataURL(),source:comparisonSource,dirty:editorDirty});
    if (undoImages.length>20) undoImages.shift();
    redoImages=[];
    if (compare) comparisonSource=canvas;
    else if (!brushMode) comparisonSource=null;
}
function stepImage(redo) {
    const stack = redo ? redoImages : undoImages;
    if (!stack.length) return showNotification('暂无更多步骤，已保存的修改可在操作历史恢复','info');
    if (_sam2Mode) exitSam2Mode();
    if (cropMode) toggleCropMode();
    if (brushMode) exitBrushMode();
    (redo ? undoImages : redoImages).push({url:imageSnapshot().toDataURL(),source:comparisonSource,dirty:editorDirty});
    const state=stack.pop(), img=editById('editor-img');
    comparisonSource=state.source; editorDirty=state.dirty;
    img.onload=()=>{ originalImage=img; delete img.dataset.hasAlpha; fitImageToEditor(); updateImageInfo(); updateButtonStates(); };
    img.src=state.url;
}
function compareImages() {
    if (!comparisonSource) return showNotification('请先移除背景，再对比处理前后','info');
    const body=datasetDialog('背景移除对比 · 左侧为原图');
    body.innerHTML='<canvas class="w-full" style="max-height:60vh;object-fit:contain;background:#ddd"></canvas><input aria-label="对比位置" type="range" class="w-full" value="50">';
    const view=body.querySelector('canvas'), control=body.querySelector('input');
    const after=imageSnapshot();
    view.width=after.width; view.height=after.height;
    control.oninput=()=>{
        const ctx=view.getContext('2d'), x=view.width*control.value/100;
        ctx.clearRect(0,0,view.width,view.height); ctx.drawImage(after,0,0);
        ctx.save(); ctx.beginPath();ctx.rect(0,0,x,view.height);ctx.clip();ctx.drawImage(comparisonSource,0,0);ctx.restore();
        ctx.fillStyle='#3b82f6';ctx.fillRect(x,0,Math.max(1,view.width/400),view.height);
    };
    control.oninput();
}
function drawMaskPreview(ctx, mask, bounds) {
    const layer=document.createElement('canvas');
    layer.width=ctx.canvas.width; layer.height=ctx.canvas.height;
    const paint=layer.getContext('2d');
    paint.drawImage(mask,bounds.x,bounds.y,bounds.w,bounds.h);
    const image=paint.getImageData(0,0,layer.width,layer.height);
    for(let i=0;i<image.data.length;i+=4) {
        const value=image.data[i]; image.data[i]=245; image.data[i+1]=65; image.data[i+2]=60;
        image.data[i+3]=_sam2Invert?255-value:value;
    }
    paint.putImageData(image,0,0);ctx.drawImage(layer,0,0);
}
