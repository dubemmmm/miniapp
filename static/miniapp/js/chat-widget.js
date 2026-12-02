/* Chat assistant widget (templates/partials/chat_widget.html).
 *
 * Posts to /api/chat/ and renders the answer as it streams in. Replies are
 * never inserted as HTML: everything is built with DOM nodes and textContent.
 * The conversation id and transcript live in sessionStorage, so the chat
 * survives moving between pages in the same tab and ends with the tab.
 */
(() => {
    const CHAT_ENDPOINT = '/api/chat/';
    const LEAD_ENDPOINT = '/api/chat/lead/';
    const ID_KEY = 'cw-chat-id';
    const LOG_KEY = 'cw-chat-log';
    const OPEN_KEY = 'cw-chat-open';
    const FALLBACK = "Sorry, I couldn't get an answer just now. Please try again in a moment.";

    const $ = (id) => document.getElementById(id);
    const el = (tag, className, text) => {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined) node.textContent = text;
        return node;
    };

    const store = {
        get(key) { try { return sessionStorage.getItem(key); } catch (_) { return null; } },
        set(key, value) { try { sessionStorage.setItem(key, value); } catch (_) { /* private mode */ } },
        remove(key) { try { sessionStorage.removeItem(key); } catch (_) { /* private mode */ } },
    };

    const getCookie = (name) => {
        const match = document.cookie.match('(^|;)\\s*' + name + '\\s*=\\s*([^;]+)');
        return match ? decodeURIComponent(match.pop()) : '';
    };

    let memoryId = null;
    const newId = () => (window.crypto && crypto.randomUUID ? crypto.randomUUID() : `chat-${Date.now()}-${Math.random().toString(36).slice(2)}`);
    const getChatId = () => {
        let id = store.get(ID_KEY) || memoryId;
        if (!id) {
            id = newId();
            store.set(ID_KEY, id);
        }
        memoryId = id;
        return id;
    };

    let wrapper, body, input, sendButton, adviserBar;
    let log = [];           // [{role, text, cards}]
    let busy = false;
    let leadSent = false;

    const saveLog = () => store.set(LOG_KEY, JSON.stringify({ log: log.slice(-40), leadSent }));
    const scrollToBottom = () => { body.scrollTop = body.scrollHeight; };

    // -- Safe formatting ----------------------------------------------------
    // Supports what the assistant actually writes: paragraphs, "- " lists,
    // **bold** and links to pages on this site. Anything else stays plain text.

    const appendInline = (parent, text) => {
        const pattern = /\*\*([^*]+)\*\*|\[([^\]]+)\]\((\/[^)\s]*)\)/g;
        let last = 0;
        let match;
        while ((match = pattern.exec(text)) !== null) {
            if (match.index > last) parent.appendChild(document.createTextNode(text.slice(last, match.index)));
            if (match[1] !== undefined) {
                parent.appendChild(el('strong', '', match[1]));
            } else if (!match[3].startsWith('//')) {
                const link = el('a', '', match[2]);
                link.href = match[3];
                parent.appendChild(link);
            } else {
                parent.appendChild(document.createTextNode(match[2]));
            }
            last = pattern.lastIndex;
        }
        if (last < text.length) parent.appendChild(document.createTextNode(text.slice(last)));
    };

    const renderText = (bubble, text) => {
        bubble.replaceChildren();
        let list = null;
        let paragraph = null;
        text.split('\n').forEach((rawLine) => {
            const line = rawLine.trimEnd();
            const bullet = line.match(/^\s*(?:[-*•]|\d+[.)])\s+(.*)$/);
            if (bullet) {
                if (!list) { list = el('ul'); bubble.appendChild(list); }
                paragraph = null;
                const item = el('li');
                appendInline(item, bullet[1]);
                list.appendChild(item);
            } else if (!line.trim()) {
                list = null;
                paragraph = null;
            } else {
                list = null;
                if (paragraph) {
                    paragraph.appendChild(document.createElement('br'));
                } else {
                    paragraph = el('p');
                    bubble.appendChild(paragraph);
                }
                appendInline(paragraph, line.replace(/^#+\s*/, ''));
            }
        });
    };

    const renderCards = (cards) => {
        const row = el('div', 'chat-cards');
        cards.forEach((card) => {
            if (typeof card.url !== 'string' || !card.url.startsWith('/') || card.url.startsWith('//')) return;
            const link = el('a', 'chat-card');
            link.href = card.url;
            link.appendChild(el('span', 'chat-card-name', card.name || 'View development'));
            const meta = [card.area, card.price].filter(Boolean).join(' · ');
            if (meta) link.appendChild(el('span', 'chat-card-meta', meta));
            row.appendChild(link);
        });
        return row;
    };

    const addBubble = (role, text, cards) => {
        const bubble = el('div', `chat-message ${role === 'user' ? 'user' : 'bot'}`);
        if (role === 'user') bubble.textContent = text;
        else renderText(bubble, text || '');
        body.appendChild(bubble);
        if (cards && cards.length) body.appendChild(renderCards(cards));
        return bubble;
    };

    const greeting = () => {
        const name = wrapper.dataset.propertyName;
        return name
            ? `Hi there! Ask me anything about ${name}, or about any of our other developments.`
            : "Hi there! I'm here to help you learn more about our properties. Ask me anything.";
    };

    const showAdviserBar = () => {
        if (adviserBar && wrapper.dataset.inapp && !leadSent && log.some((m) => m.role === 'bot')) {
            adviserBar.hidden = false;
        }
    };

    const renderAll = () => {
        body.replaceChildren();
        addBubble('bot', greeting());
        log.forEach((entry) => addBubble(entry.role, entry.text, entry.cards));
        if (adviserBar) adviserBar.hidden = true;
        showAdviserBar();
        scrollToBottom();
    };

    const setBusy = (value) => {
        busy = value;
        sendButton.disabled = value;
    };

    // -- Sending ------------------------------------------------------------

    const typingIndicator = () => {
        const holder = el('div', 'chat-message bot');
        const dots = el('div', 'typing-indicator');
        for (let i = 0; i < 3; i += 1) dots.appendChild(el('div', 'typing-dot'));
        holder.appendChild(dots);
        return holder;
    };

    const readStream = async (response, onEvent) => {
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        for (;;) {
            const { value, done } = await reader.read();
            if (done) break;
            buffer += decoder.decode(value, { stream: true });
            const lines = buffer.split('\n');
            buffer = lines.pop();
            lines.forEach((line) => {
                if (!line.trim()) return;
                try { onEvent(JSON.parse(line)); } catch (_) { /* skip a malformed line */ }
            });
        }
        if (buffer.trim()) {
            try { onEvent(JSON.parse(buffer)); } catch (_) { /* ignore */ }
        }
    };

    const sendMessage = async () => {
        const message = input.value.trim();
        if (!message || busy) return;

        addBubble('user', message);
        log.push({ role: 'user', text: message });
        saveLog();
        input.value = '';
        setBusy(true);

        const typing = typingIndicator();
        body.appendChild(typing);
        scrollToBottom();

        let bubble = null;
        let status = null;
        let text = '';
        let cards = [];
        let limitReached = false;

        const ensureBubble = () => {
            if (!bubble) {
                typing.remove();
                bubble = el('div', 'chat-message bot');
                body.appendChild(bubble);
            }
            return bubble;
        };
        const clearStatus = () => { if (status) { status.remove(); status = null; } };

        const onEvent = (event) => {
            if (event.type === 'text') {
                clearStatus();
                text += event.delta || '';
                renderText(ensureBubble(), text);
            } else if (event.type === 'status') {
                clearStatus();
                typing.remove();
                status = el('div', 'chat-status', event.text || 'Checking…');
                body.appendChild(status);
            } else if (event.type === 'properties') {
                cards = Array.isArray(event.cards) ? event.cards : [];
            } else if (event.type === 'error' || event.type === 'limit') {
                clearStatus();
                if (event.type === 'limit') limitReached = true;
                text = text.trim() ? `${text.trim()}\n\n${event.message || FALLBACK}` : (event.message || FALLBACK);
                renderText(ensureBubble(), text);
            }
            scrollToBottom();
        };

        try {
            const response = await fetch(CHAT_ENDPOINT, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCookie('csrftoken') },
                body: JSON.stringify({
                    chatId: getChatId(),
                    message,
                    route: 'general',
                    page: window.location.pathname,
                    propertyId: wrapper.dataset.propertyId || null,
                }),
            });
            const type = response.headers.get('Content-Type') || '';
            if (type.includes('ndjson') && response.body) {
                await readStream(response, onEvent);
            } else {
                // The n8n backend (and plain errors) answer with one JSON object.
                let data = {};
                try { data = await response.json(); } catch (_) { data = {}; }
                text = String(data.output || data.error || FALLBACK);
            }
        } catch (error) {
            console.error('Chat widget error:', error);
            if (!text.trim()) text = 'Sorry, something went wrong. Please try again.';
        }

        clearStatus();
        typing.remove();
        if (!text.trim()) text = FALLBACK;
        renderText(ensureBubble(), text);
        if (cards.length) body.appendChild(renderCards(cards));
        log.push({ role: 'bot', text, cards });
        saveLog();
        if (limitReached) {
            const restart = el('button', 'chat-inline-button', 'Start a new chat');
            restart.type = 'button';
            restart.addEventListener('click', resetChat);
            body.appendChild(restart);
        }
        showAdviserBar();
        setBusy(false);
        scrollToBottom();
    };

    const resetChat = () => {
        if (busy) return;
        store.remove(ID_KEY);
        store.remove(LOG_KEY);
        memoryId = null;
        log = [];
        leadSent = false;
        renderAll();
        input.focus();
    };

    // -- Speak to an adviser ------------------------------------------------

    const field = (form, name, label, type, required) => {
        const control = el('input');
        control.type = type;
        control.name = name;
        control.placeholder = label;
        control.setAttribute('aria-label', label);
        control.required = required;
        form.appendChild(control);
        return control;
    };

    const showLeadForm = () => {
        if ($('chat-lead-form')) { $('chat-lead-form').scrollIntoView({ block: 'nearest' }); return; }
        adviserBar.hidden = true;

        const form = el('form', 'chat-lead-form');
        form.id = 'chat-lead-form';
        form.noValidate = false;
        form.appendChild(el('p', 'chat-lead-title', 'Leave your details and an adviser will pick this conversation up.'));
        const names = el('div', 'chat-lead-row');
        form.appendChild(names);
        field(names, 'first_name', 'First name', 'text', true);
        field(names, 'last_name', 'Last name', 'text', true);
        field(form, 'email', 'Email address', 'email', true);
        field(form, 'phone', 'Phone (optional)', 'tel', false);
        const trap = field(form, 'website', 'Website', 'text', false);   // honeypot
        trap.className = 'chat-lead-trap';
        trap.tabIndex = -1;
        trap.autocomplete = 'off';

        const consentLabel = el('label', 'chat-lead-consent');
        const consent = el('input');
        consent.type = 'checkbox';
        consent.name = 'consent';
        consent.required = true;
        consentLabel.appendChild(consent);
        consentLabel.appendChild(el('span', '', 'I agree to be contacted about my enquiry.'));
        form.appendChild(consentLabel);

        const error = el('p', 'chat-lead-error');
        error.hidden = true;
        form.appendChild(error);
        const submit = el('button', 'chat-lead-submit', 'Send to an adviser');
        submit.type = 'submit';
        form.appendChild(submit);

        form.addEventListener('submit', async (event) => {
            event.preventDefault();
            if (!form.reportValidity()) return;
            submit.disabled = true;
            error.hidden = true;
            const data = Object.fromEntries(new FormData(form).entries());
            const payload = {
                ...data,
                consent: consent.checked,
                chatId: getChatId(),
                propertyId: wrapper.dataset.propertyId || null,
            };
            try {
                const response = await fetch(LEAD_ENDPOINT, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCookie('csrftoken') },
                    body: JSON.stringify(payload),
                });
                let result = {};
                try { result = await response.json(); } catch (_) { result = {}; }
                if (response.ok && result.success) {
                    form.remove();
                    leadSent = true;
                    const thanks = `Thanks, ${data.first_name}. An adviser will be in touch within 2 business hours. You can keep asking me questions in the meantime.`;
                    addBubble('bot', thanks);
                    log.push({ role: 'bot', text: thanks });
                    saveLog();
                    if (typeof window.cwTrack === 'function') window.cwTrack('chat_lead');
                } else {
                    const fieldErrors = result.errors ? Object.values(result.errors).flat().join(' ') : '';
                    error.textContent = result.error || fieldErrors || 'Sorry, that did not go through. Please try again.';
                    error.hidden = false;
                    submit.disabled = false;
                }
            } catch (_) {
                error.textContent = 'Sorry, that did not go through. Please try again.';
                error.hidden = false;
                submit.disabled = false;
            }
            scrollToBottom();
        });

        body.appendChild(form);
        scrollToBottom();
        form.querySelector('input').focus();
    };

    // -- Open / close -------------------------------------------------------

    const openWidget = () => {
        $('chat-widget-container').style.display = 'flex';
        $('chat-widget-button').style.display = 'none';
        store.set(OPEN_KEY, '1');
        scrollToBottom();
    };

    const closeWidget = () => {
        $('chat-widget-container').style.display = 'none';
        $('chat-widget-button').style.display = 'flex';
        store.remove(OPEN_KEY);
    };

    const init = () => {
        wrapper = $('chat-widget-wrapper');
        body = $('chat-widget-body');
        input = $('chat-widget-input');
        sendButton = $('chat-widget-send');
        adviserBar = $('chat-widget-adviser');
        if (!wrapper || !body || !input || !sendButton) return;

        try {
            const saved = JSON.parse(store.get(LOG_KEY) || 'null');
            if (saved && Array.isArray(saved.log)) {
                log = saved.log.filter((m) => m && typeof m.text === 'string');
                leadSent = Boolean(saved.leadSent);
            }
        } catch (_) { log = []; }
        renderAll();

        $('chat-widget-button').addEventListener('click', () => { openWidget(); input.focus(); });
        $('chat-widget-close').addEventListener('click', closeWidget);
        $('chat-widget-reset').addEventListener('click', resetChat);
        sendButton.addEventListener('click', sendMessage);
        input.addEventListener('keydown', (event) => {
            if (event.key === 'Enter' && !event.shiftKey) {
                event.preventDefault();
                sendMessage();
            }
        });
        if ($('chat-widget-adviser-button')) $('chat-widget-adviser-button').addEventListener('click', showLeadForm);

        // Stay open across pages once the visitor has started a conversation.
        if (store.get(OPEN_KEY) && log.length) openWidget(); else closeWidget();
    };

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
    window.closeChatWidget = closeWidget;
})();
