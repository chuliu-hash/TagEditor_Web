let jobTimer, lastJob, jobSequence = 0;
const jobLabels = {running:'运行中', pausing:'本批结束后暂停', paused:'已暂停', cancelling:'正在取消', cancelled:'已取消', complete:'已完成'};
async function setupJobs() {
    const defaults = await datasetJson('/thresholds');
    const cfg = JSON.parse(localStorage.getItem(datasetKey('settings')) || '{}');
    byId('general-limit').value = cfg.general_threshold ?? defaults.general_threshold;
    byId('character-limit').value = cfg.character_threshold ?? defaults.character_threshold;
    byId('job-strategy').value = cfg.strategy || 'missing';
    byId('manual-protection').checked = cfg.protect !== false;
    await pollJob();
}
function jobSettings() {
    const options = {strategy:byId('job-strategy').value, protect:byId('manual-protection').checked,
        general_threshold:byId('general-limit').valueAsNumber, character_threshold:byId('character-limit').valueAsNumber};
    localStorage.setItem(datasetKey('settings'),JSON.stringify(options));
    return options;
}
async function executeAutoTag(kind, regenerate=false) {
    try {
        await saveCaption();
        const options = jobSettings();
        if (regenerate) {
            if (!revision || !confirm('重新生成当前图片的描述？此操作会替换已有描述。')) return;
            Object.assign(options,{strategy:'overwrite',protect:false});
        }
        const images = regenerate ? [currentImageName] : scopeNames();
        if (!images.length) throw Error('请选择图片');
        if (kind==='refilter') {
            const r = await datasetJson('/refilter',{...options,images});
            closeAutoTagModal(); refreshCurrentImage();
            showNotification('更新 '+r.updated+' 张，跳过 '+r.skipped+' 张，失败 '+r.failures.length+' 张',r.failures.length?'warning':'success');
            return;
        }
        await pollJob({action:'start',kind,images,...options},true);
    } catch (error) { showNotification(error.message,'error'); }
}
async function pollJob(command, show=false) {
    clearTimeout(jobTimer);
    const seq = ++jobSequence;
    try {
        const {job} = await datasetJson('/jobs',command);
        if (jobSequence !== seq) return;
        if (!job) { if (show) showNotification('当前数据集暂无任务','info'); return; }
        if (show) { closeAutoTagModal(); byId('progress-modal').classList.remove('hidden'); }
        const active = ['running','pausing','cancelling'].includes(job.state);
        const pct = Math.round(100*job.done/job.total);
        byId('job-status').textContent = '任务 · '+jobLabels[job.state]+' '+pct+'%';
        byId('progress-title').textContent = (job.kind==='wd14'?'WD14 标签':'VLM 描述')+' · '+jobLabels[job.state];
        byId('progress-item').textContent = job.message || job.item;
        byId('progress-subtitle').textContent = '成功 '+(job.done-job.skipped-job.failures.length)+'　跳过 '+job.skipped+'　失败 '+job.failures.length+'　'+job.speed+' 张/秒'+(active && job.eta!=null?'　预计剩余 '+job.eta+' 秒':'');
        byId('progress-count').textContent = job.done+' / '+job.total;
        byId('progress-percent').textContent = byId('progress-bar').style.width = pct+'%';
        const errors = byId('progress-errors'); errors.classList.toggle('hidden',!job.failures.length);
        errors.style.whiteSpace='pre-wrap'; errors.textContent=job.failures.map(f=>f.item+'　'+f.error).join('\n');
        const buttons = byId('job-actions'); buttons.replaceChildren();
        const commandButton = (label,action)=>buttons.append(actionButton(label,()=>pollJob({action,id:job.id},true)));
        if (job.state==='running') commandButton('暂停','pause');
        if (job.state==='paused') commandButton('继续','resume');
        if (['paused','running'].includes(job.state)) commandButton('取消','cancel');
        if (!active && job.state!=='paused' && job.failures.length) commandButton('重试失败项','retry');
        if (active) jobTimer = setTimeout(pollJob,1200);
        else if (lastJob && lastJob.state!==job.state) refreshCurrentImage();
        lastJob = job;
    } catch(error) {
        showNotification(error.message,'error');
        if (!command) jobTimer = setTimeout(pollJob,5000);
    }
}
