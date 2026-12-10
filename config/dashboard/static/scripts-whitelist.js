// State Management
let initialData = [];
let currentData = [];
let envEntries = [];
let builtinEntries = [];
let clientIp = '';
let clientIpCoveredReadonly = false;
let hasUnsavedChanges = false;
let currentSort = { column: 'ip', direction: 'asc' };
let rowIdToDelete = null;

// Selectors
const whitelistBody = document.getElementById('whitelist-body');
const saveBtn = document.getElementById('save-btn');
const addRowBtn = document.getElementById('add-row-btn');
const addMyIpBtn = document.getElementById('add-my-ip-btn');
const addMyIpLabel = document.getElementById('add-my-ip-label');
const searchInput = document.getElementById('search-input');
const unsavedBanner = document.getElementById('unsaved-notification');
const readonlyListEl = document.getElementById('readonly-whitelist-list');
const readonlyCountBadge = document.getElementById('readonly-count-badge');
const toastEl = document.getElementById('toast');

function updateNotificationPadding() {
    if (unsavedBanner && unsavedBanner.classList.contains('show')) {
        document.body.classList.add('has-notification');
    } else {
        document.body.classList.remove('has-notification');
    }
}

window.hideToast = function() {
    if (toastEl) toastEl.classList.remove('show');
};

document.addEventListener('DOMContentLoaded', () => {
    // Sticky header logic
    const header = document.querySelector('header');
    const headerSpacer = document.createElement('div');
    headerSpacer.className = 'header-spacer';
    header.after(headerSpacer);

    window.addEventListener('scroll', () => {
        if (window.innerWidth > 768) {
            if (window.scrollY > 50) {
                header.classList.add('header-scrolled');
                headerSpacer.style.display = 'block';
                headerSpacer.style.height = header.offsetHeight + 'px';
            } else {
                header.classList.remove('header-scrolled');
                headerSpacer.style.display = 'none';
            }
        } else {
            header.classList.remove('header-scrolled');
            headerSpacer.style.display = 'none';
        }
    });

    loadWhitelist();

    saveBtn.addEventListener('click', saveAndApply);
    addRowBtn.addEventListener('click', addEmptyRow);
    addMyIpBtn.addEventListener('click', addClientIpRow);
    searchInput.addEventListener('input', () => renderTable());

    document.querySelectorAll('#whitelist-table .sortable').forEach(th => {
        th.addEventListener('click', () => {
            const column = th.getAttribute('data-sort');
            handleSort(column);
        });
    });

    // Confirm modal
    const confirmModal = document.getElementById('confirm-modal');
    const confirmMsg = document.getElementById('confirm-msg');
    const cancelConfirmBtn = document.getElementById('cancel-confirm-btn');
    const confirmDeleteBtn = document.getElementById('confirm-delete-btn');

    cancelConfirmBtn.addEventListener('click', () => {
        rowIdToDelete = null;
        confirmModal.classList.remove('show');
    });

    confirmDeleteBtn.addEventListener('click', () => {
        confirmModal.classList.remove('show');
        if (rowIdToDelete) {
            removeRowById(rowIdToDelete);
            rowIdToDelete = null;
        }
    });

    // Help modal
    const helpBtn = document.getElementById('help-btn');
    const helpModal = document.getElementById('help-modal');
    const closeHelpBtn = document.getElementById('close-help-btn');
    const closeHelpFooterBtn = document.getElementById('close-help-footer-btn');
    if (helpBtn && helpModal) {
        helpBtn.addEventListener('click', () => helpModal.classList.add('show'));
        const closeHelp = () => helpModal.classList.remove('show');
        if (closeHelpBtn) closeHelpBtn.addEventListener('click', closeHelp);
        if (closeHelpFooterBtn) closeHelpFooterBtn.addEventListener('click', closeHelp);
    }

    // Warn on navigation if unsaved changes exist
    window.addEventListener('beforeunload', (e) => {
        if (hasUnsavedChanges) {
            e.preventDefault();
            e.returnValue = '';
        }
    });

    // Table delegation
    whitelistBody.addEventListener('input', (e) => {
        const input = e.target;
        const tr = input.closest('tr');
        input.classList.remove('input-error');
        if (tr && !tr.querySelector('.input-error')) {
            tr.classList.remove('row-error');
        }
        if (!tr) return;

        const row = currentData.find(r => r._id === tr.dataset.id);
        if (!row) return;

        if (input.classList.contains('whitelist-ip-input')) {
            row.ip = input.value.trim();
            updateRowDirtyState(tr, row);
            checkForChanges();
            updateAddMyIpButton();
        } else if (input.classList.contains('whitelist-comment-input')) {
            row.comment = input.value;
            updateRowDirtyState(tr, row);
            checkForChanges();
        }
    });

    whitelistBody.addEventListener('change', (e) => {
        const input = e.target;
        const tr = input.closest('tr');
        if (!tr) return;
        const row = currentData.find(r => r._id === tr.dataset.id);
        if (!row) return;

        if (input.classList.contains('whitelist-enabled-toggle')) {
            row.enabled = !!input.checked;
            checkForChanges();
            renderTable();
            updateAddMyIpButton();
        }
    });

    whitelistBody.addEventListener('click', (e) => {
        const delBtn = e.target.closest('.delete-whitelist-btn');
        if (!delBtn) return;
        const tr = delBtn.closest('tr');
        if (!tr) return;
        const row = currentData.find(r => r._id === tr.dataset.id);
        if (!row) return;

        if (row.isNew && !row.ip.trim()) {
            removeRowById(row._id);
            return;
        }
        rowIdToDelete = row._id;
        confirmMsg.textContent = `Remove '${row.ip || 'this empty row'}' from the whitelist? You still need to click "Save & Apply" to activate changes.`;
        confirmModal.classList.add('show');
    });
});

async function parseJsonSafe(response) {
    try {
        return await response.json();
    } catch {
        return null;
    }
}

function httpErrorMessage(response, fallback) {
    if (response.status === 401) return 'Session expired. Please reload the page and sign in again.';
    if (response.status === 403) return 'Security token expired (403). Please reload the page and try again.';
    if (response.status === 429) return 'Rate limit exceeded (429). Please wait a few seconds and retry.';
    return fallback || `Server returned HTTP ${response.status}.`;
}

async function loadWhitelist() {
    try {
        const response = await fetch('/dm-api/whitelist');
        const payload = await parseJsonSafe(response);
        if (!response.ok || !payload) {
            throw new Error((payload && payload.message) || httpErrorMessage(response, 'Failed to load whitelist configuration'));
        }

        currentData = (payload.entries || []).map(entry => ({
            _id: crypto.randomUUID(),
            ip: entry.ip || '',
            comment: entry.comment || '',
            enabled: entry.enabled !== false,
            isNew: false,
        }));
        initialData = JSON.parse(JSON.stringify(currentData));
        envEntries = payload.env_entries || [];
        builtinEntries = payload.builtin_entries || [];
        clientIp = payload.client_ip || '';
        clientIpCoveredReadonly = !!payload.client_ip_covered_readonly;

        renderTable();
        renderReadonlyList();
        checkForChanges();
        updateAddMyIpButton();
    } catch (err) {
        showToast('Error loading IP whitelist: ' + err.message, 'danger', true);
    }
}

function updateAddMyIpButton() {
    if (!addMyIpBtn || !clientIp) {
        if (addMyIpBtn) addMyIpBtn.classList.add('display-none');
        return;
    }
    addMyIpBtn.classList.remove('display-none');

    const localMatch = currentData.some(r => r.enabled && equivalenceKeyClient(r.ip) === equivalenceKeyClient(clientIp));
    const alreadyCovered = clientIpCoveredReadonly || localMatch;

    if (alreadyCovered) {
        addMyIpBtn.disabled = true;
        addMyIpLabel.textContent = `Your IP (${clientIp}) is whitelisted`;
    } else {
        addMyIpBtn.disabled = false;
        addMyIpLabel.textContent = `Add my IP (${clientIp})`;
    }
}

function addEmptyRow() {
    const newRow = {
        _id: crypto.randomUUID(),
        ip: '',
        comment: '',
        enabled: true,
        isNew: true,
    };
    currentData.unshift(newRow);
    searchInput.value = '';
    renderTable();
    checkForChanges();

    const input = whitelistBody.querySelector(`tr[data-id="${newRow._id}"] .whitelist-ip-input`);
    if (input) input.focus();
}

function addClientIpRow() {
    if (!clientIp) return;
    const disabledMatch = currentData.find(r => r.ip.trim().toLowerCase() === clientIp.toLowerCase());
    if (disabledMatch) {
        disabledMatch.enabled = true;
        if (!disabledMatch.comment) disabledMatch.comment = 'Admin IP';
        renderTable();
        checkForChanges();
        updateAddMyIpButton();
        return;
    }

    const newRow = {
        _id: crypto.randomUUID(),
        ip: clientIp,
        comment: 'Admin IP',
        enabled: true,
        isNew: true,
    };
    currentData.unshift(newRow);
    searchInput.value = '';
    renderTable();
    checkForChanges();
    updateAddMyIpButton();

    const commentInput = whitelistBody.querySelector(`tr[data-id="${newRow._id}"] .whitelist-comment-input`);
    if (commentInput) commentInput.focus();
}

function removeRowById(id) {
    currentData = currentData.filter(r => r._id !== id);
    renderTable();
    checkForChanges();
    updateAddMyIpButton();
}

function isRowDirty(row) {
    const orig = initialData.find(o => o._id === row._id);
    if (!orig) return true;
    return (
        orig.ip.trim() !== row.ip.trim() ||
        orig.comment.trim() !== row.comment.trim() ||
        !!orig.enabled !== !!row.enabled
    );
}

function updateRowDirtyState(tr, row) {
    tr.classList.remove('row-unsaved-tint', 'row-disabled-tint');
    if (isRowDirty(row)) {
        tr.classList.add('row-unsaved-tint');
    } else if (!row.enabled) {
        tr.classList.add('row-disabled-tint');
    }
}

function checkForChanges() {
    let changed = currentData.length !== initialData.length;
    if (!changed) {
        for (const row of currentData) {
            if (isRowDirty(row)) {
                changed = true;
                break;
            }
        }
    }

    hasUnsavedChanges = changed;
    saveBtn.disabled = !changed;
    if (changed) {
        unsavedBanner.classList.add('show');
    } else {
        unsavedBanner.classList.remove('show');
    }
    updateNotificationPadding();
}

function renderTable() {
    const query = searchInput.value.toLowerCase().trim();
    const sortedData = [...currentData];

    // Keep brand-new rows at top when no search filter is active so they stay visible
    if (currentSort.column) {
        sortedData.sort((a, b) => {
            if (a.isNew !== b.isNew) return a.isNew ? -1 : 1;
            const valA = (a[currentSort.column] || '').toString().toLowerCase();
            const valB = (b[currentSort.column] || '').toString().toLowerCase();
            if (valA < valB) return currentSort.direction === 'asc' ? -1 : 1;
            if (valA > valB) return currentSort.direction === 'asc' ? 1 : -1;
            return 0;
        });
    }

    const filtered = query
        ? sortedData.filter(r =>
              (r.ip || '').toLowerCase().includes(query) ||
              (r.comment || '').toLowerCase().includes(query)
          )
        : sortedData;

    document.querySelectorAll('#whitelist-table .sortable').forEach(th => {
        th.classList.remove('asc', 'desc');
        if (th.getAttribute('data-sort') === currentSort.column) {
            th.classList.add(currentSort.direction);
        }
    });

    whitelistBody.innerHTML = '';
    if (filtered.length === 0) {
        whitelistBody.innerHTML = `
            <tr>
                <td colspan="4" class="captcha-empty-cell">
                    ${currentData.length === 0
                        ? 'No custom whitelist entries yet. Click "Add IP / CIDR" to add one.'
                        : 'No entries match your search filter.'}
                </td>
            </tr>
        `;
        if (window.lucide) lucide.createIcons();
        return;
    }

    filtered.forEach(row => {
        const tr = document.createElement('tr');
        tr.dataset.id = row._id;
        updateRowDirtyState(tr, row);

        tr.innerHTML = `
            <td data-label="Enabled" class="cell-center-middle">
                <input type="checkbox" class="whitelist-enabled-toggle" ${row.enabled ? 'checked' : ''} title="Enable or disable this whitelist entry">
            </td>
            <td data-label="IP / CIDR">
                <input type="text" class="data-input whitelist-ip-input" value="${escapeHtml(row.ip)}" placeholder="e.g. 203.0.113.10 or 198.51.100.0/24">
            </td>
            <td data-label="Comment / Label">
                <input type="text" class="data-input whitelist-comment-input" maxlength="120" value="${escapeHtml(row.comment)}" placeholder="e.g. Office VPN">
            </td>
            <td data-label="Action" class="cell-center">
                <button type="button" class="btn btn-danger btn-xs delete-whitelist-btn" title="Remove entry">
                    <i data-lucide="trash-2"></i>
                </button>
            </td>
        `;
        whitelistBody.appendChild(tr);
    });

    if (window.lucide) lucide.createIcons();
}

function renderReadonlyList() {
    if (!readonlyListEl) return;

    const total = builtinEntries.length + envEntries.length;
    if (readonlyCountBadge) {
        readonlyCountBadge.textContent = `${total} ${total === 1 ? 'entry' : 'entries'}`;
    }

    const items = [
        ...builtinEntries.map(e => ({ ...e, source: 'Built-in', badgeClass: 'whitelist-badge-builtin' })),
        ...envEntries.map(e => ({ ...e, source: '.env', badgeClass: 'whitelist-badge-env' })),
    ];

    if (items.length === 0) {
        readonlyListEl.innerHTML = '<div class="whitelist-readonly-empty">No read-only entries configured.</div>';
        return;
    }

    readonlyListEl.innerHTML = items.map(item => `
        <div class="whitelist-readonly-item">
            <span class="whitelist-readonly-ip">${escapeHtml(item.ip)}</span>
            <span class="whitelist-readonly-comment">${escapeHtml(item.comment || '')}</span>
            <span class="whitelist-badge ${item.badgeClass}">${escapeHtml(item.source)}</span>
        </div>
    `).join('');
}

function isValidIpv4(ip) {
    const parts = ip.split('.');
    if (parts.length !== 4) return false;
    return parts.every(p => /^\d{1,3}$/.test(p) && Number(p) >= 0 && Number(p) <= 255 && String(Number(p)) === p);
}

function isValidIpv6(ip) {
    if (!ip.includes(':')) return false;
    // Let URL parser check strict RFC 4291 literal syntax
    try {
        new URL(`http://[${ip}]/`);
        return true;
    } catch {
        return false;
    }
}

function validateIpOrCidrClient(raw, enforceMinPrefix = true) {
    const cleaned = (raw || '').trim();
    if (!cleaned) return 'IP address or CIDR cannot be empty.';

    if (cleaned.includes('/')) {
        const parts = cleaned.split('/');
        if (parts.length !== 2 || !/^\d{1,3}$/.test(parts[1]) || String(Number(parts[1])) !== parts[1]) {
            return `Invalid CIDR notation '${cleaned}'.`;
        }
        const host = parts[0];
        const prefix = Number(parts[1]);

        if (isValidIpv4(host)) {
            if (prefix === 0) return "Prefix '/0' is not allowed.";
            if (prefix > 32) return `Invalid IPv4 prefix '/${prefix}'.`;
            if (enforceMinPrefix && prefix < 16) return `IPv4 CIDR prefix must be /16 or narrower (got /${prefix}).`;
            return null;
        }
        if (isValidIpv6(host)) {
            if (prefix === 0) return "Prefix '/0' is not allowed.";
            if (prefix > 128) return `Invalid IPv6 prefix '/${prefix}'.`;
            if (enforceMinPrefix && prefix < 48) return `IPv6 CIDR prefix must be /48 or narrower (got /${prefix}).`;
            return null;
        }
        return `Invalid CIDR address '${cleaned}'.`;
    }

    if (isValidIpv4(cleaned) || isValidIpv6(cleaned)) {
        return null;
    }
    return `Invalid IP address or CIDR '${cleaned}'.`;
}

function equivalenceKeyClient(raw) {
    const cleaned = (raw || '').trim().toLowerCase();
    if (cleaned.endsWith('/32') && isValidIpv4(cleaned.slice(0, -3))) {
        return cleaned.slice(0, -3);
    }
    if (cleaned.endsWith('/128') && isValidIpv6(cleaned.slice(0, -4))) {
        return cleaned.slice(0, -4);
    }
    return cleaned;
}

function validateData() {
    const errors = [];
    const seen = new Set();

    whitelistBody.querySelectorAll('tr').forEach(tr => {
        tr.classList.remove('row-error');
        tr.querySelectorAll('.input-error').forEach(el => el.classList.remove('input-error'));
    });

    currentData.forEach(row => {
        const rawIp = (row.ip || '').trim();
        const tr = whitelistBody.querySelector(`tr[data-id="${row._id}"]`);
        const markError = (msg) => {
            errors.push(`[${rawIp || 'Empty'}] ${msg}`);
            if (tr) {
                tr.classList.add('row-error');
                const ipInput = tr.querySelector('.whitelist-ip-input');
                if (ipInput) ipInput.classList.add('input-error');
            }
        };

        const orig = initialData.find(o => o._id === row._id);
        const enforceMinPrefix = !(orig && orig.ip.trim() === rawIp);
        const err = validateIpOrCidrClient(rawIp, enforceMinPrefix);
        if (err) {
            markError(err);
            return;
        }

        const key = equivalenceKeyClient(rawIp);
        if (seen.has(key)) {
            markError('Duplicate IP or CIDR entry.');
            return;
        }
        seen.add(key);
    });

    return errors;
}

async function saveAndApply() {
    const errors = validateData();
    if (errors.length > 0) {
        showToast('Validation failed. Please correct the highlighted entries.', 'danger', true, errors);
        return;
    }

    saveBtn.disabled = true;
    saveBtn.innerHTML = '<i class="animate-spin" data-lucide="loader-2"></i> Applying...';
    if (window.lucide) lucide.createIcons();

    try {
        const payload = currentData.map(row => ({
            ip: (row.ip || '').trim(),
            comment: (row.comment || '').trim(),
            enabled: !!row.enabled,
        }));

        const response = await fetch('/dm-api/whitelist', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': csrfToken,
            },
            body: JSON.stringify(payload),
        });

        const result = await parseJsonSafe(response);
        if (!response.ok || !result) {
            const errResult = result || {};
            if (errResult.errors && errResult.errors.length > 0) {
                errResult.errors.forEach(err => {
                    const match = err.match(/^\[([^\]]+)\]/);
                    if (match) {
                        const rawTag = match[1].trim();
                        const errIp = equivalenceKeyClient(rawTag);
                        currentData
                            .filter(r =>
                                equivalenceKeyClient(r.ip) === errIp ||
                                (r.ip || '').trim().toLowerCase() === rawTag.toLowerCase() ||
                                (!r.ip.trim() && rawTag === 'Empty')
                            )
                            .forEach(row => {
                                const tr = whitelistBody.querySelector(`tr[data-id="${row._id}"]`);
                                if (tr) {
                                    tr.classList.add('row-error');
                                    const ipInput = tr.querySelector('.whitelist-ip-input');
                                    if (ipInput) ipInput.classList.add('input-error');
                                }
                            });
                    }
                });
            }
            const errMsg = errResult.message || httpErrorMessage(response, 'Failed to apply whitelist.');
            showToast(errMsg, 'danger', true, errResult.errors || []);
            saveBtn.disabled = false;
            return;
        }

        currentData = (result.entries || []).map(entry => ({
            _id: crypto.randomUUID(),
            ip: entry.ip || '',
            comment: entry.comment || '',
            enabled: entry.enabled !== false,
            isNew: false,
        }));
        initialData = JSON.parse(JSON.stringify(currentData));
        if (typeof result.client_ip_covered_readonly === 'boolean') {
            clientIpCoveredReadonly = result.client_ip_covered_readonly;
        }
        hasUnsavedChanges = false;

        renderTable();
        checkForChanges();
        updateAddMyIpButton();

        if (result.warnings && result.warnings.length > 0) {
            showToast('Whitelist saved with warnings.', 'warning', true, result.warnings);
        } else {
            showToast('Whitelist saved and applied! Traefik & CrowdSec updated.', 'success', false);
        }
    } catch (err) {
        showToast('Network error while applying whitelist: ' + err.message, 'danger', true);
        saveBtn.disabled = false;
    } finally {
        saveBtn.innerHTML = '<i data-lucide="check-circle-2"></i> Save &amp; Apply';
        if (window.lucide) lucide.createIcons();
    }
}

function handleSort(column) {
    if (currentSort.column === column) {
        currentSort.direction = currentSort.direction === 'asc' ? 'desc' : 'asc';
    } else {
        currentSort.column = column;
        currentSort.direction = 'asc';
    }
    renderTable();
}
