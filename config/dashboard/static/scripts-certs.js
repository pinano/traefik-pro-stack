/**
 * Certs Manager — Client-side Search, Sort, Sticky Header & Help Modal
 * Extracted from certs.html inline script for maintainability.
 */

document.addEventListener('DOMContentLoaded', () => {
    // ==========================================
    // Sticky Header Logic
    // ==========================================
    initStickyHeader();

    // ==========================================
    // Help Modal Logic
    // ==========================================
    initHelpModal();

    // ==========================================
    // Prune Unused Certificates
    // ==========================================
    initPrune();

    // ==========================================
    // Client-side Search & Sort
    // ==========================================
    const tableBody = document.getElementById('certs-body');
    const searchInput = document.getElementById('search-input');
    const headers = document.querySelectorAll('.sortable');

    let rows = Array.from(tableBody.querySelectorAll('tr'));

    // Simple Client-side Search
    searchInput.addEventListener('input', (e) => {
        const term = e.target.value.toLowerCase();
        rows.forEach(row => {
            const text = row.textContent.toLowerCase();
            row.style.display = text.includes(term) ? '' : 'none';
        });
    });

    // Simple Client-side Sort
    let currentSort = { column: null, direction: 'asc' };

    headers.forEach(header => {
        // Add sort icons if missing
        if (!header.querySelector('.sort-icon')) {
            header.innerHTML += ' <i data-lucide="chevrons-up-down" class="sort-icon default" style="width:14px; height:14px; vertical-align:middle; opacity:0.5;"></i>';
            lucide.createIcons({ root: header });
        }

        header.addEventListener('click', () => {
            const column = header.dataset.sort;
            const headerRow = header.parentElement;
            const index = Array.from(headerRow.children).indexOf(header);

            // Reset icons
            document.querySelectorAll('.sort-icon').forEach(icon => {
                icon.setAttribute('data-lucide', 'chevrons-up-down');
                icon.style.opacity = '0.5';
                icon.style.color = '';
            });
            lucide.createIcons();

            if (currentSort.column === column) {
                currentSort.direction = currentSort.direction === 'asc' ? 'desc' : 'asc';
            } else {
                currentSort.column = column;
                currentSort.direction = 'asc';
            }

            // Update current icon
            const targetIcon = header.querySelector('.sort-icon');
            if (currentSort.direction === 'asc') {
                targetIcon.setAttribute('data-lucide', 'chevron-up');
            } else {
                targetIcon.setAttribute('data-lucide', 'chevron-down');
            }
            targetIcon.style.opacity = '1';
            targetIcon.style.color = 'var(--primary-color)';
            lucide.createIcons({ root: header });

            // Sort rows
            const sortedRows = rows.sort((a, b) => {
                const aCell = a.children[index];
                const bCell = b.children[index];
                const aSortVal = aCell.getAttribute('data-sort-value');
                const bSortVal = bCell.getAttribute('data-sort-value');

                if (aSortVal !== null && bSortVal !== null) {
                    const aNum = parseFloat(aSortVal) || 0;
                    const bNum = parseFloat(bSortVal) || 0;
                    return currentSort.direction === 'asc' ? aNum - bNum : bNum - aNum;
                }

                const aVal = aCell.textContent.trim();
                const bVal = bCell.textContent.trim();

                return currentSort.direction === 'asc'
                    ? aVal.localeCompare(bVal)
                    : bVal.localeCompare(aVal);
            });

            // Re-append rows
            sortedRows.forEach(row => tableBody.appendChild(row));

            // Re-assign rows to keep current order for next ops
            rows = sortedRows;
        });
    });
});

/**
 * Prune Unused Certificates — preview dead certificates (expired, obsolete,
 * superseded) and remove them from acme.json after explicit confirmation.
 * Classification and removal live server-side (utils/cert_prune.py), shared
 * with the prune-certs.py CLI, so this UI can never delete anything the
 * CLI would not.
 */
function initPrune() {
    const pruneBtn = document.getElementById('prune-btn');
    const modal = document.getElementById('prune-modal');
    if (!pruneBtn || !modal) return;

    const listEl = document.getElementById('prune-list');
    const warningEl = document.getElementById('prune-traefik-warning');
    const confirmBtn = document.getElementById('confirm-prune-btn');
    const closeBtn = document.getElementById('close-prune-btn');
    const cancelBtn = document.getElementById('cancel-prune-btn');
    let lastPreviewTraefikRunning = false;

    const closeModal = () => modal.classList.remove('show');
    closeBtn.addEventListener('click', closeModal);
    cancelBtn.addEventListener('click', closeModal);
    modal.addEventListener('click', (e) => {
        if (e.target === modal) closeModal();
    });

    const requestPrune = (payload) => fetch('/dm-api/certs-prune', {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
            'X-CSRFToken': (typeof csrfToken !== 'undefined') ? csrfToken : '',
            'Content-Type': 'application/json'
        },
        body: JSON.stringify(payload)
    });

    const waitUntilBack = (maxAttempts = 30) => new Promise((resolve) => {
        let attempt = 0;
        const poll = setInterval(() => {
            attempt += 1;
            // Any HTTP response means Traefik is routing to the dashboard again.
            fetch('/dm-api/services', { credentials: 'same-origin' })
                .then(() => { clearInterval(poll); resolve(true); })
                .catch(() => {});
            if (attempt >= maxAttempts) { clearInterval(poll); resolve(false); }
        }, 1200);
    });

    pruneBtn.addEventListener('click', async () => {
        pruneBtn.disabled = true;
        try {
            const resp = await requestPrune({ dry_run: true });
            const body = await parseJsonSafe(resp);
            if (showSaveFailureToast(resp)) return;
            if (!resp.ok || !body) {
                showToast((body && body.message) || 'Prune preview failed.', 'danger', true);
                return;
            }
            if (!body.removals || body.removals.length === 0) {
                showToast('acme.json is already clean. No certificates to prune.', 'info');
                return;
            }
            lastPreviewTraefikRunning = !!body.traefik_running;
            listEl.innerHTML = body.removals.map(r => `
                <li class="help-item-flex-border">
                    <div class="help-cmd-badge">${escapeHtml(r.main)}</div>
                    <div class="help-cmd-desc">${escapeHtml(r.reason)}</div>
                </li>`).join('');
            warningEl.hidden = !body.traefik_running;
            modal.classList.add('show');
        } catch (err) {
            showToast('Prune preview failed: ' + err, 'danger', true);
        } finally {
            pruneBtn.disabled = false;
        }
    });

    confirmBtn.addEventListener('click', async () => {
        confirmBtn.disabled = true;
        confirmBtn.textContent = 'Pruning...';
        try {
            const resp = await requestPrune({
                dry_run: false,
                safe: lastPreviewTraefikRunning
            });
            const body = await parseJsonSafe(resp);
            if (showSaveFailureToast(resp)) return;
            if (!resp.ok || !body) {
                showToast((body && body.message) || 'Prune failed.', 'danger', true);
                return;
            }
            const details = body.backup_path ? [`📦 Backup: ${body.backup_path}`] : [];
            closeModal();
            if (body.traefik_restarting) {
                showToast('Pruned. Restarting Traefik — a few seconds of downtime for all routes…', 'info', true, details);
                const back = await waitUntilBack();
                if (back) {
                    window.location.reload();
                } else {
                    showToast('Traefik is taking longer than expected. Please reload this page manually.', 'danger', true);
                }
                return;
            }
            showToast(body.message || 'Certificates pruned successfully.', 'info', true, details);
            setTimeout(() => window.location.reload(), 2000);
        } catch (err) {
            showToast('Prune failed: ' + err, 'danger', true);
        } finally {
            confirmBtn.disabled = false;
            confirmBtn.textContent = 'Confirm & prune';
        }
    });
}
