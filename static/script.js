document.addEventListener('DOMContentLoaded', function() {
    const configuredMaxBytes = Number.parseInt(document.body.dataset.maxUploadBytes, 10);
    const configuredMaxMb = Number.parseInt(document.body.dataset.maxUploadMb, 10);
    const MAX_UPLOAD_BYTES = Number.isSafeInteger(configuredMaxBytes) && configuredMaxBytes > 0
        ? configuredMaxBytes
        : 100 * 1024 * 1024;
    const MAX_UPLOAD_MB = Number.isSafeInteger(configuredMaxMb) && configuredMaxMb > 0
        ? configuredMaxMb
        : Math.ceil(MAX_UPLOAD_BYTES / (1024 * 1024));
    const configuredMaxTextChars = Number.parseInt(document.body.dataset.maxTextChars, 10);
    const MAX_TEXT_CHARS = Number.isSafeInteger(configuredMaxTextChars) && configuredMaxTextChars > 0
        ? configuredMaxTextChars
        : 250000;

    const transcriptionForm = document.getElementById('transcriptionForm');
    const audioFileInput = document.getElementById('audioFile');
    const audioFileLabel = document.getElementById('audioFileLabel');
    const fileSummary = document.getElementById('fileSummary');
    const fileNameDisplay = document.getElementById('fileNameDisplay');
    const fileMetaDisplay = document.getElementById('fileMetaDisplay');
    const submitBtn = document.getElementById('submitBtn');
    const statusMessage = document.getElementById('statusMessage');
    const workspaceStatus = document.getElementById('workspaceStatus');
    const resultContent = document.getElementById('resultContent');
    const emptyState = document.getElementById('emptyState');
    const activeViewLabel = document.getElementById('activeViewLabel');
    const resultStats = document.getElementById('resultStats');
    const transcriptionResult = document.getElementById('transcriptionResult');
    const copyBtn = document.getElementById('copyBtn');
    const recalibrateBtn = document.getElementById('recalibrateBtn');
    const summarizeBtn = document.getElementById('summarizeBtn');
    const generateNotesBtn = document.getElementById('generateNotesBtn');
    const sourceTab = document.getElementById('sourceTab');
    const summaryTab = document.getElementById('summaryTab');
    const notesTab = document.getElementById('notesTab');
    const footView = document.getElementById('footView');
    const footChars = document.getElementById('footChars');
    const viewTabs = [sourceTab, summaryTab, notesTab];
    const resultsWorkspace = document.querySelector('.workspace');
    const railPanel = document.querySelector('.rail');

    const featureConfigured = {
        s2t: document.body.dataset.s2tConfigured === 'true',
        calibration: document.body.dataset.calibrationConfigured === 'true',
        summary: document.body.dataset.summaryConfigured === 'true',
        notes: document.body.dataset.notesConfigured === 'true'
    };

    const viewLabels = {
        source: '原文',
        summary: '摘要',
        notes: '笔记'
    };

    let selectedFile = null;
    let currentRawTranscription = '';
    let currentCalibratedText = '';
    let summaryText = '';
    let notesText = '';
    let activeView = 'source';
    let busy = false;
    let copyResetTimer = null;

    // 判断“是否有可见文本”时不复制整串内容（25 万字文本的 trim() 会额外分配一份副本）。
    const BLANK_TEXT_PATTERN = /^\s*$/;

    function hasVisibleText(text) {
        return typeof text === 'string' && !BLANK_TEXT_PATTERN.test(text);
    }

    function getButtonLabel(button) {
        const label = button.querySelector('[data-button-label]');
        return label ? label.textContent : button.textContent;
    }

    function setButtonLabel(button, text) {
        const label = button.querySelector('[data-button-label]');
        if (label) {
            label.textContent = text;
        } else {
            button.textContent = text;
        }
    }

    function formatFileSize(bytes) {
        if (!Number.isFinite(bytes) || bytes < 0) return '大小未知';
        if (bytes < 1024) return `${bytes} B`;
        if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
        return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    }

    function getFileType(file) {
        const extension = file.name.includes('.') ? file.name.split('.').pop() : '';
        return extension ? extension.toUpperCase() : '音频';
    }

    // D7：error 必须 assertive，success/info 保持 polite（语义不变）。
    // 实现选择：单一活区 + 动态 aria-live，而不是动态加 role="alert"，原因：
    //   1) role 在运行时切换会被部分读屏器（NVDA/JAWS 的 role 缓存）当成「新区域重新注册」，
    //      切回 polite 时反而可能丢播报；aria-live 的显式值按 ARIA 1.2 覆盖 role="status" 的
    //      隐式 polite，语义精确、只有一个区域、aria-describedby 的引用目标也保持稳定。
    //   2) 活区结点自首屏就存在于 DOM，且只在 hidden=false 之后才写入文本——文本插入的那一刻
    //      区域必须在无障碍树里，否则部分读屏器整条不播。
    const STATUS_LIVE_LEVEL = { error: 'assertive', success: 'polite', info: 'polite' };
    let invalidControl = null;
    let statusSeq = 0;

    // 错误归属：aria-invalid 只挂在「用户需要修的那个控件」上，其余一律摘掉。
    function markInvalidControl(control) {
        if (invalidControl && invalidControl !== control
            && typeof invalidControl.removeAttribute === 'function') {
            invalidControl.removeAttribute('aria-invalid');
        }
        invalidControl = control || null;
        if (invalidControl) {
            invalidControl.setAttribute('aria-invalid', 'true');
        }
    }

    function updateStatus(message, type, source) {
        const nextMessage = message || '';
        const isError = Boolean(nextMessage) && type === 'error';
        statusSeq += 1;
        // 强度先落地，再写文本：读屏器在文本插入的瞬间读取活区属性。
        statusMessage.setAttribute('aria-live', STATUS_LIVE_LEVEL[type] || 'polite');
        statusMessage.className = 'status-message';
        markInvalidControl(isError ? source : null);
        if (!nextMessage || !type) {
            statusMessage.textContent = '';
            statusMessage.hidden = true;
            return;
        }
        statusMessage.classList.add(type);
        statusMessage.hidden = false;
        if (statusMessage.textContent === nextMessage) {
            // 同一条消息连续出现两次（例如重试同样失败）：DOM 文本没有变化，活区默认不二次播报。
            // 先清空再在下一个任务写回，并用序号防止延迟写回覆盖更新的消息。
            const seq = statusSeq;
            statusMessage.textContent = '';
            window.setTimeout(function() {
                if (seq === statusSeq) statusMessage.textContent = nextMessage;
            }, 0);
            return;
        }
        statusMessage.textContent = nextMessage;
    }

    function updateWorkspaceStatus() {
        const hasResult = hasVisibleText(currentCalibratedText);
        document.body.dataset.stage = busy ? 'busy'
            : hasResult ? 'done'
            : selectedFile ? 'ready' : 'idle';
        if (busy) {
            workspaceStatus.textContent = '正在处理';
            workspaceStatus.dataset.state = 'busy';
            return;
        }
        if (hasResult) {
            workspaceStatus.textContent = '处理完成';
            workspaceStatus.dataset.state = 'done';
            return;
        }
        if (selectedFile) {
            workspaceStatus.textContent = '准备就绪';
            workspaceStatus.dataset.state = 'ready';
            return;
        }
        workspaceStatus.textContent = '等待音频';
        workspaceStatus.dataset.state = 'idle';
    }

    function getDisplayedText() {
        if (activeView === 'summary') return summaryText;
        if (activeView === 'notes') return notesText;
        return currentCalibratedText;
    }

    // 统计码点数量（代理对算 1 个字符），不通过 Array.from 复制整份文本。
    // 结果按文本内容缓存，renderView/updateButtons 一次渲染里会反复问同一个字符串。
    const charCountCache = new Map();
    const CHAR_COUNT_CACHE_LIMIT = 8;

    function countCharacters(text) {
        if (!text) return 0;
        const cached = charCountCache.get(text);
        if (cached !== undefined) return cached;
        let count = 0;
        for (let index = 0; index < text.length; index += 1) {
            const code = text.charCodeAt(index);
            if (code >= 0xd800 && code <= 0xdbff && index + 1 < text.length) {
                const next = text.charCodeAt(index + 1);
                if (next >= 0xdc00 && next <= 0xdfff) index += 1;
            }
            count += 1;
        }
        if (charCountCache.size >= CHAR_COUNT_CACHE_LIMIT) charCountCache.clear();
        charCountCache.set(text, count);
        return count;
    }

    function updateButtons() {
        const hasSource = hasVisibleText(currentCalibratedText);
        const rawWithinLimit = countCharacters(currentRawTranscription) <= MAX_TEXT_CHARS;
        const sourceWithinLimit = countCharacters(currentCalibratedText) <= MAX_TEXT_CHARS;
        submitBtn.disabled = busy || !selectedFile || !featureConfigured.s2t;
        recalibrateBtn.disabled = busy || !featureConfigured.calibration || !hasVisibleText(currentRawTranscription) || !rawWithinLimit;
        summarizeBtn.disabled = busy || !featureConfigured.summary || !hasSource || !sourceWithinLimit;
        generateNotesBtn.disabled = busy || !featureConfigured.notes || !hasSource || !sourceWithinLimit;
        copyBtn.disabled = busy || !hasVisibleText(getDisplayedText());
        sourceTab.disabled = !hasSource;
        summaryTab.disabled = !hasVisibleText(summaryText);
        notesTab.disabled = !hasVisibleText(notesText);
        updateWorkspaceStatus();
    }

    function renderView(view) {
        if (view === 'summary' && !hasVisibleText(summaryText)) return;
        if (view === 'notes' && !hasVisibleText(notesText)) return;
        // 未知视图名回退到原文，避免 activeView 变成没有标签的值。
        activeView = viewLabels[view] ? view : 'source';

        const displayedText = getDisplayedText();
        const charCount = countCharacters(displayedText);
        const hasText = hasVisibleText(displayedText);
        transcriptionResult.textContent = displayedText;
        activeViewLabel.textContent = viewLabels[activeView];
        resultStats.textContent = `${charCount.toLocaleString('zh-CN')} 字符`;
        // 页脚与结果区在同一次渲染里更新，不再靠观察者二次回读 DOM。
        footView.textContent = viewLabels[activeView];
        footChars.textContent = charCount.toLocaleString('zh-CN');
        emptyState.hidden = hasText;
        resultContent.hidden = !hasText;

        viewTabs.forEach(function(tab) {
            const selected = tab.dataset.view === activeView;
            tab.classList.toggle('is-active', selected);
            tab.setAttribute('aria-selected', String(selected));
        });

        setButtonLabel(summarizeBtn, summaryText ? '重新生成摘要' : '生成摘要');
        setButtonLabel(generateNotesBtn, notesText ? '重新生成笔记' : '生成笔记');
        updateButtons();
    }

    function resetDerivedResults() {
        summaryText = '';
        notesText = '';
        activeView = 'source';
        renderView('source');
    }

    function clearResults() {
        currentRawTranscription = '';
        currentCalibratedText = '';
        summaryText = '';
        notesText = '';
        activeView = 'source';
        if (copyResetTimer !== null) {
            window.clearTimeout(copyResetTimer);
            copyResetTimer = null;
        }
        setButtonLabel(copyBtn, '复制');
        copyBtn.classList.remove('copied-success', 'copied-error');
        renderView('source');
    }

    // D4：把焦点移交给工作区。落点选 #workspace（main landmark），不选 #statusMessage：
    //   1) #workspace 已有 aria-labelledby="workspaceTitle" + tabindex="-1"，
    //      读屏会播报「转录工作区 主区域」，语义清楚，且不进 Tab 序、不破坏顺序；
    //   2) #statusMessage 是 aria-live="polite" 活区，程序化聚焦会让同一句话被
    //      「活区播报 + 聚焦播报」读两遍；
    //   3) #statusMessage 在无消息时是 hidden，聚焦隐藏元素会静默失败、焦点继续留在
    //      BODY —— 那正是本缺陷，落点必须永远可见；#workspace 永远可见。
    // 焦点环交给 style.css:1208 的 [tabindex]:focus-visible：键盘提交亮环，鼠标提交不亮。
    function moveFocusToWorkspace() {
        if (typeof resultsWorkspace.focus !== 'function') return false;
        resultsWorkspace.focus();
        return document.activeElement === resultsWorkspace;
    }

    // D4 配套（同一根因：busy 期间整页可停点消失）：768 档左轨 aside.rail 是
    // overflow-y:auto 的滚动容器（实测 scrollHeight 570/644 > clientHeight 349）。
    // 闲时它内部还有 INPUT#audioFile 可聚焦，键盘能进去滚；setBusy(true) 把文件输入
    // 与提交按钮一起 disabled 后，滚动容器里一个可聚焦后代都不剩，键盘用户既进不去也
    // 滚不动，axe 直接报 scrollable-region-focusable(serious)@aside。
    // 按「真的溢出才进 Tab 序」同步 tabindex：溢出的档位（768）补 0，不溢出的档位
    // （375 overflow:visible / 1440 scrollHeight==clientHeight）保持 -1，不制造空停点。
    // 只在 load 与每次 setBusy 切换时重算：溢出与否真正致命的时刻就是 busy 期间，
    // 而那次重算一定发生在提交当下，窗口尺寸的后续变化会在下一次提交时被校正。
    function syncRailScrollability() {
        if (!railPanel) return;
        const overflowing = railPanel.scrollHeight > railPanel.clientHeight + 1;
        railPanel.tabIndex = overflowing ? 0 : -1;
    }

    function setBusy(nextBusy) {
        busy = nextBusy;
        audioFileInput.disabled = nextBusy;
        audioFileLabel.classList.toggle('is-disabled', nextBusy);
        transcriptionForm.setAttribute('aria-busy', String(nextBusy));
        resultsWorkspace.setAttribute('aria-busy', String(nextBusy));
        // D4 配套：busy 期间表单与工作区按钮全部 disabled，整页没有可停点，键盘用户
        // 按 Tab 只会在页首两个链接间打转。把状态消息在忙时放进 Tab 序（tabIndex 0），
        // 忙完退回 -1，静态页面不产生多余停点。role/aria-live 值一律不动（属 D7 范围）。
        statusMessage.tabIndex = nextBusy ? 0 : -1;
        updateButtons();
        // 按钮文案变化会改变左轨内容高度，busy 前后各校一次滚动容器是否还需进 Tab 序。
        syncRailScrollability();
    }

    function extractErrorMessage(data, fallback) {
        if (typeof data?.error === 'string') return data.error;
        if (typeof data?.error?.message === 'string') return data.error.message;
        if (typeof data?.message === 'string') return data.message;
        return fallback;
    }

    async function fetchJson(url, options) {
        const response = await fetch(url, options);
        let data;
        try {
            data = await response.json();
        } catch (_error) {
            throw new Error(`服务返回了无效响应 (状态 ${response.status})`);
        }
        if (!response.ok) {
            throw new Error(extractErrorMessage(data, `请求失败 (状态 ${response.status})`));
        }
        return data;
    }

    function handleTranscriptionSuccess(data, operationType) {
        if (!hasVisibleText(data.transcription)) {
            throw new Error(`${operationType}返回了空文本`);
        }
        if (hasVisibleText(data.raw_transcription)) {
            currentRawTranscription = data.raw_transcription;
        }
        currentCalibratedText = data.transcription;
        resetDerivedResults();
        const overProcessingLimit = countCharacters(currentCalibratedText) > MAX_TEXT_CHARS;
        const messageType = data.is_calibrated ? 'success' : 'info';
        const baseMessage = data.calibration_message || `${operationType}完成。`;
        updateStatus(
            overProcessingLimit
                ? `${baseMessage} 文本超过 ${MAX_TEXT_CHARS.toLocaleString('zh-CN')} 字符，已禁用校准、摘要和笔记处理。`
                : baseMessage,
            overProcessingLimit ? 'info' : messageType
        );
    }

    function handleSelectedFile(file) {
        clearResults();
        updateStatus('', null);

        if (!file) {
            selectedFile = null;
            fileSummary.hidden = true;
            audioFileLabel.classList.remove('has-file');
            updateButtons();
            return;
        }
        if (file.size === 0) {
            selectedFile = null;
            audioFileInput.value = '';
            fileSummary.hidden = true;
            audioFileLabel.classList.remove('has-file');
            updateStatus('音频文件不能为空。', 'error', audioFileInput);
            updateButtons();
            return;
        }
        if (file.size > MAX_UPLOAD_BYTES) {
            selectedFile = null;
            audioFileInput.value = '';
            fileSummary.hidden = true;
            audioFileLabel.classList.remove('has-file');
            updateStatus(`音频文件过大，最大支持 ${MAX_UPLOAD_MB} MB。`, 'error', audioFileInput);
            updateButtons();
            return;
        }

        selectedFile = file;
        fileNameDisplay.textContent = file.name;
        fileMetaDisplay.textContent = `${getFileType(file)} · ${formatFileSize(file.size)}`;
        fileSummary.hidden = false;
        audioFileLabel.classList.add('has-file');
        updateButtons();
    }

    audioFileInput.addEventListener('change', function(event) {
        handleSelectedFile(event.target.files[0]);
    });

    ['dragenter', 'dragover'].forEach(function(eventName) {
        audioFileLabel.addEventListener(eventName, function(event) {
            event.preventDefault();
            if (!busy) audioFileLabel.classList.add('is-dragging');
        });
    });

    ['dragleave', 'drop'].forEach(function(eventName) {
        audioFileLabel.addEventListener(eventName, function(event) {
            event.preventDefault();
            audioFileLabel.classList.remove('is-dragging');
        });
    });

    audioFileLabel.addEventListener('drop', function(event) {
        if (busy) return;
        const file = event.dataTransfer?.files?.[0];
        if (!file) return;
        try {
            const transfer = new DataTransfer();
            transfer.items.add(file);
            audioFileInput.files = transfer.files;
        } catch (_error) {
            audioFileInput.value = '';
        }
        handleSelectedFile(file);
    });

    viewTabs.forEach(function(tab) {
        tab.addEventListener('click', function() {
            renderView(tab.dataset.view);
        });
    });

    transcriptionForm.addEventListener('submit', async function(event) {
        event.preventDefault();
        // form.requestSubmit() / 输入框回车都不经过 submitBtn.disabled，
        // 必须在提交处理器里自己守一道，否则 busy 期间会重复打上游接口。
        if (busy) return;
        if (!selectedFile) {
            updateStatus('未选择音频文件。', 'error', audioFileInput);
            return;
        }
        if (!featureConfigured.s2t) {
            updateStatus('语音转录服务尚未配置。', 'error', submitBtn);
            return;
        }

        const formData = new FormData();
        formData.append('audio_file', selectedFile);
        const originalText = getButtonLabel(submitBtn);
        // D4：setBusy(true) 会同时 disabled #submitBtn 与 #audioFile，浏览器把焦点
        // 抛回 BODY，键盘用户在转录期间失去位置。只接管「本来就该是我们的」焦点：
        // 提交按钮 / 文件输入 / 已经掉到 body（Safari 点按钮不聚焦）。用户此刻若把
        // 焦点放在别处（例如页首链接），一律不抢。
        const focusWillBeLost = document.activeElement === submitBtn
            || document.activeElement === audioFileInput
            || document.activeElement === document.body;
        updateStatus('正在上传并转录音频...', 'info');
        setBusy(true);
        setButtonLabel(submitBtn, '转录中');
        // 放在 setBusy 之后：此时 disabled 已生效、焦点要么已被浏览器抛回 BODY、要么
        // 仍是待禁用的按钮，两种情况下都从「丢失状态」接管到工作区；busy 结束时
        // 不回调到 submitBtn（不抢焦点，保持用户下一步 Tab 的连续性）。
        if (focusWillBeLost) moveFocusToWorkspace();

        try {
            const data = await fetchJson('/api/transcribe', { method: 'POST', body: formData });
            if (data.status !== 'success') {
                throw new Error(extractErrorMessage(data, '转录结果格式无效。'));
            }
            handleTranscriptionSuccess(data, '转录');
        } catch (error) {
            console.error('转录错误:', error);
            clearResults();
            updateStatus(`转录失败: ${error.message}`, 'error', submitBtn);
        } finally {
            setButtonLabel(submitBtn, originalText);
            setBusy(false);
        }
    });

    recalibrateBtn.addEventListener('click', async function() {
        if (!hasVisibleText(currentRawTranscription)) {
            updateStatus('没有可校准的原始转录。', 'info');
            return;
        }

        const originalText = getButtonLabel(recalibrateBtn);
        updateStatus('正在重新校准文本...', 'info');
        setBusy(true);
        setButtonLabel(recalibrateBtn, '校准中');
        try {
            const data = await fetchJson('/api/recalibrate', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ raw_transcription: currentRawTranscription })
            });
            if (data.status !== 'success') {
                throw new Error(extractErrorMessage(data, '重新校准失败。'));
            }
            handleTranscriptionSuccess(data, '重新校准');
        } catch (error) {
            console.error('重新校准错误:', error);
            updateStatus(`重新校准失败: ${error.message}`, 'error', recalibrateBtn);
        } finally {
            setButtonLabel(recalibrateBtn, originalText);
            setBusy(false);
        }
    });

    summarizeBtn.addEventListener('click', async function() {
        if (!hasVisibleText(currentCalibratedText)) {
            updateStatus('没有可生成摘要的文本。', 'info');
            return;
        }

        const originalText = getButtonLabel(summarizeBtn);
        updateStatus('正在生成摘要...', 'info');
        setBusy(true);
        setButtonLabel(summarizeBtn, '生成中');
        try {
            const data = await fetchJson('/api/summarize', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ text_to_summarize: currentCalibratedText })
            });
            if (!hasVisibleText(data.summary)) {
                throw new Error('服务未返回有效摘要。');
            }
            summaryText = data.summary;
            renderView('summary');
            updateStatus('摘要已生成。', 'success');
        } catch (error) {
            console.error('生成摘要错误:', error);
            // 失败时保留用户当前所在视图，只提示错误，不强行跳回原文。
            updateStatus(`摘要生成失败: ${error.message}`, 'error', summarizeBtn);
        } finally {
            setButtonLabel(summarizeBtn, summaryText ? '重新生成摘要' : originalText);
            setBusy(false);
        }
    });

    generateNotesBtn.addEventListener('click', async function() {
        if (!hasVisibleText(currentCalibratedText)) {
            updateStatus('没有可生成笔记的文本。', 'info');
            return;
        }

        const originalText = getButtonLabel(generateNotesBtn);
        updateStatus('正在生成结构化笔记...', 'info');
        setBusy(true);
        setButtonLabel(generateNotesBtn, '生成中');
        try {
            const data = await fetchJson('/api/generatenote', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ text_to_process: currentCalibratedText })
            });
            if (!hasVisibleText(data.notes)) {
                throw new Error('服务未返回有效笔记。');
            }
            notesText = data.notes;
            renderView('notes');
            updateStatus('笔记已生成。', 'success');
        } catch (error) {
            console.error('生成笔记错误:', error);
            updateStatus(`笔记生成失败: ${error.message}`, 'error', generateNotesBtn);
        } finally {
            setButtonLabel(generateNotesBtn, notesText ? '重新生成笔记' : originalText);
            setBusy(false);
        }
    });

    async function writeToClipboard(text) {
        if (navigator.clipboard && window.isSecureContext) {
            try {
                await navigator.clipboard.writeText(text);
                return;
            } catch (_error) {
                // Permission can be denied even in secure contexts; fall back
                // to the legacy textarea strategy instead of failing outright.
            }
        }
        const textarea = document.createElement('textarea');
        textarea.value = text;
        textarea.setAttribute('readonly', '');
        textarea.style.position = 'fixed';
        textarea.style.opacity = '0';
        document.body.appendChild(textarea);
        let copied = false;
        try {
            textarea.select();
            copied = document.execCommand('copy');
        } catch (_error) {
            copied = false;
        } finally {
            // 无论复制成功与否都要摘掉临时节点，否则失败路径会往 DOM 里堆 textarea。
            textarea.remove();
        }
        if (!copied) throw new Error('浏览器不支持复制操作');
    }

    copyBtn.addEventListener('click', async function() {
        const textToCopy = getDisplayedText();
        if (!hasVisibleText(textToCopy)) {
            updateStatus('当前视图没有可复制的内容。', 'info');
            return;
        }

        if (copyResetTimer !== null) {
            window.clearTimeout(copyResetTimer);
        }
        copyBtn.classList.remove('copied-success', 'copied-error');
        try {
            await writeToClipboard(textToCopy);
            setButtonLabel(copyBtn, '已复制');
            copyBtn.classList.add('copied-success');
        } catch (error) {
            console.error('无法复制文本:', error);
            setButtonLabel(copyBtn, '复制失败');
            copyBtn.classList.add('copied-error');
        }
        copyResetTimer = window.setTimeout(function() {
            setButtonLabel(copyBtn, '复制');
            copyBtn.classList.remove('copied-success', 'copied-error');
            copyResetTimer = null;
        }, 2000);
    });

    if (!featureConfigured.s2t) {
        submitBtn.title = '语音转录服务尚未配置';
    }
    if (!featureConfigured.calibration) {
        recalibrateBtn.title = '校准服务尚未配置';
    }
    if (!featureConfigured.summary) {
        summarizeBtn.title = '摘要服务尚未配置';
    }
    if (!featureConfigured.notes) {
        generateNotesBtn.title = '笔记服务尚未配置';
    }

    clearResults();
    updateButtons();
    syncRailScrollability();
});
