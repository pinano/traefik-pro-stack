document.addEventListener('DOMContentLoaded', () => {
    const domainsBody = document.getElementById('domains-body');
    const systemDomainBody = document.getElementById('system-domain-body');
    const saveBtn = document.getElementById('save-btn');
    const checkBtn = document.getElementById('validate-btn');
    const exportBtn = document.getElementById('export-btn');
    const deployBtn = document.getElementById('deploy-btn');
    const deployNotification = document.getElementById('deploy-notification');
    const deployNotificationIcon = document.getElementById('deploy-notification-icon');
    const deployNotificationText = document.getElementById('deploy-notification-text');
    const searchInput = document.getElementById('search-input');
    const addRowBtn = document.getElementById('add-row-btn');
    const globalDropdown = document.getElementById('global-service-dropdown');
    const sortableHeaders = document.querySelectorAll('.sortable');
    const unsavedNotification = document.getElementById('unsaved-notification');
    const restartModal = document.getElementById('restart-modal');
    const restartModalTitle = document.getElementById('restart-modal-title');
    const logContainer = document.getElementById('log-container');
    const closeModalBtn = document.getElementById('close-modal-btn');
    const toast = document.getElementById('toast');
    const deletedDomainsBody = document.getElementById('deleted-domains-body');
    // Header Sticky Logic
    const header = document.querySelector('header');
    let headerSpacer = document.createElement('div');
    headerSpacer.className = 'header-spacer';
    header.after(headerSpacer);

    window.addEventListener('scroll', () => {
        if (window.innerWidth > 768) { // Only on desktop
            const stickyThreshold = 50;
            if (window.scrollY > stickyThreshold) {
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

    let activeServiceInput = null;
    let highlightedServiceIndex = -1;

    // Modal elements for Confirmation
    const confirmModal = document.getElementById('confirm-modal');
    const confirmDeleteBtn = document.getElementById('confirm-delete-btn');
    const cancelDeleteBtn = document.getElementById('cancel-delete-btn');
    const confirmMsg = document.getElementById('confirm-msg');
    const confirmTitle = document.getElementById('confirm-modal-title');

    // Help Modal elements
    const helpBtn = document.getElementById('help-btn');
    const helpModal = document.getElementById('help-modal');
    const closeHelpBtn = document.getElementById('close-help-btn');
    const closeHelpFooterBtn = document.getElementById('close-help-footer-btn');

    let allDomains = [];
    let pristineData = ''; // JSON string of domains as they exist on server
    let allServices = [];
    // Canonical pseudo-services that configure the domain itself instead of
    // pointing to a backend — pinned to the top of the dropdown and styled
    // distinctly so they never blend into real services.
    const SPECIAL_SERVICES = new Set(['redirect']);
    let currentSort = { column: '_root_domain', direction: 'asc' };
    let rowToDelete = null;
    let pendingAction = null; 

    // State for root domain colors
    let rootColorMap = new Map();

    function updateRootColors() {
        const selectedStyle = document.getElementById('group-style-select')?.value || localStorage.getItem('group-style') || 'vibrant';

        // Extract unique roots, filter empty/invalid, and sort consistently
        const roots = [...new Set(allDomains.map(d => d._root_domain || getRootDomain(d.domain)))]
            .filter(r => r && r !== '-')
            .sort((a, b) => a.localeCompare(b));

        rootColorMap.clear();

        let styleContent = '';
        if (roots.length > 0) {
            roots.forEach((root, index) => {
                const varName = `--root-color-${index}`;

                if (selectedStyle === 'neutral') {
                    // Two-tone neutral theme: alternate between card-bg and neutral-alt-bg
                    const colorVal = index % 2 === 0 ? 'var(--card-bg)' : 'var(--neutral-alt-bg)';
                    styleContent += `
                        :root { ${varName}: ${colorVal}; }
                        [data-theme="dark"] { ${varName}: ${colorVal}; }
                    `;
                } else if (selectedStyle === 'soft') {
                    // Soft pastel tones with very low saturation (15% in light mode, 10% in dark mode)
                    const h = (index * 137.5) % 360;
                    const lLight = (index % 2 === 0) ? 96 : 93;
                    const sLight = 15;

                    const lDark = (index % 2 === 0) ? 14 : 17;
                    const sDark = 10;

                    styleContent += `
                        :root { ${varName}: hsl(${h}, ${sLight}%, ${lLight}%); }
                        [data-theme="dark"] { ${varName}: hsl(${h}, ${sDark}%, ${lDark}%); }
                    `;
                } else {
                    // Vibrant colors (original style)
                    const h = (index * 137.5) % 360;
                    const lLight = (index % 2 === 0) ? 94 : 88;
                    const sLight = (index % 2 === 0) ? 80 : 90;

                    const lDark = (index % 2 === 0) ? 18 : 22;
                    const sDark = (index % 2 === 0) ? 35 : 45;

                    styleContent += `
                        :root { ${varName}: hsl(${h}, ${sLight}%, ${lLight}%); }
                        [data-theme="dark"] { ${varName}: hsl(${h}, ${sDark}%, ${lDark}%); }
                    `;
                }

                rootColorMap.set(root, `var(${varName})`);
            });
        }

        // Inject dynamic style tag
        let styleTag = document.getElementById('dynamic-root-colors');
        if (!styleTag) {
            styleTag = document.createElement('style');
            styleTag.id = 'dynamic-root-colors';
            document.head.appendChild(styleTag);
        }
        styleTag.textContent = styleContent;
    }

    function getColorForRoot(rootDomain) {
        if (!rootDomain || rootDomain === '-') return 'transparent';
        return rootColorMap.get(rootDomain) || 'transparent';
    }

    

    

    function debounce(func, wait) {
        let timeout;
        return function (...args) {
            clearTimeout(timeout);
            timeout = setTimeout(() => func.apply(this, args), wait);
        };
    }

    // Debounced search handler
    const debouncedSearch = debounce(() => {
        applyFilterAndSort();
    }, 250);

    searchInput.addEventListener('input', debouncedSearch);

    

    function updateDomainField(id, key, value, tr) {
        const domainObj = allDomains.find(d => d._id === id);
        if (domainObj) {
            domainObj[key] = value.trim();
            if (key === 'domain') {
                domainObj._root_domain = getRootDomain(value.trim());
                // Update visual cell immediately
                const rootCell = tr.querySelector('.root-domain-cell');
                const newRoot = domainObj._root_domain || '-';
                if (rootCell) rootCell.textContent = newRoot;

                // Update background color
                updateRootColors();
                // Need to refresh ALL rows because relative positioning might have changed
                document.querySelectorAll('#domains-body tr').forEach(row => {
                    const r = row.querySelector('.root-domain-cell').textContent;
                    row.style.backgroundColor = getColorForRoot(r);
                });
            } else if (key === 'service_name') {
                if (value.trim().toLowerCase() === 'dashboard') {
                    tr.classList.add('row-dashboard');
                } else {
                    tr.classList.remove('row-dashboard');
                }
            }
        }
    }


    // Event Delegation for Table Inputs
    const handleTableInput = (e) => {
        if (e.target.classList.contains('data-input')) {
            const input = e.target;
            const tr = input.closest('tr');
            if (!tr) return;
            const id = tr.dataset.id;
            const key = input.dataset.key;

            // Sync value and update truth
            const val = input.value.toLowerCase();
            input.value = val;
            updateDomainField(id, key, val, tr);

            // Redirection ⇄ service coupling (see syncServiceLock)
            if (key === 'redirection') {
                syncServiceLock(tr.querySelector('input[data-key="service_name"]'));
            }

            // Reset status on change
            const domainObj = allDomains.find(d => d._id === id);
            if (domainObj) {
                domainObj._status = null;
                domainObj._validation_errors = [];
                refreshRowUnsavedState(tr, domainObj);

                // If domain changed, reset status on potential duplicates too
                if (key === 'domain') {
                    const changedDomain = val.trim().toLowerCase();
                    document.querySelectorAll('#domains-body tr, #system-domain-body tr').forEach(row => {
                        const rowId = row.dataset.id;
                        const otherObj = allDomains.find(d => d._id === rowId);
                        if (otherObj && otherObj._id !== id && (otherObj.domain || '').trim().toLowerCase() === changedDomain) {
                            otherObj._status = null;
                            otherObj._validation_errors = [];
                            const sCell = row.querySelector('.check-status-cell');
                            if (sCell) {
                                sCell.innerHTML = '<i data-lucide="help-circle" class="icon-status-pending" title="Not validated"></i>';
                                if (window.lucide) lucide.createIcons({ root: sCell });
                            }
                            row.classList.remove('row-error');
                        }
                    });
                }
            }

            const statusCell = tr.querySelector('.check-status-cell');
            if (statusCell) {
                statusCell.innerHTML = '<i data-lucide="help-circle" class="icon-status-pending" title="Not validated"></i>';
                if (window.lucide) lucide.createIcons({ root: statusCell });
            }
            tr.classList.remove('row-error');

            refreshUnsavedUI();

            // Special handling for filtering in service input
            if (input.classList.contains('service-input')) {
                input.classList.toggle('service-redirect', input.value.trim().toLowerCase() === 'redirect');
                activeServiceInput = input;
                const filter = input.value;
                highlightedServiceIndex = filter ? 0 : -1;
                renderGlobalDropdown(filter);
                updateGlobalDropdownPosition();
            }
        }
    };

    // Redirection ⇄ service coupling: a redirection target makes the domain
    // redirect-only — the service field auto-fills with 'redirect' and locks
    // until the redirection is cleared.
    function syncServiceLock(serviceInput) {
        if (!serviceInput) return;
        const tr = serviceInput.closest('tr');
        const redirectionInput = tr ? tr.querySelector('input[data-key="redirection"]') : null;
        const redirection = redirectionInput ? redirectionInput.value.trim() : '';
        serviceInput.classList.toggle('service-redirect', serviceInput.value.trim().toLowerCase() === 'redirect');
        if (redirection !== '') {
            // Forced value is a pending change (unsaved UI picks it up):
            // truth only updates when the row is saved.
            if (serviceInput.value !== 'redirect') serviceInput.value = 'redirect';
            serviceInput.readOnly = true;
            serviceInput.classList.add('service-locked');
        } else {
            serviceInput.readOnly = false;
            serviceInput.classList.remove('service-locked');
        }
    }

    domainsBody.addEventListener('input', handleTableInput);
    if (systemDomainBody) {
        systemDomainBody.addEventListener('input', handleTableInput);
    }


    domainsBody.addEventListener('focusin', (e) => {
        if (e.target.classList.contains('service-input')) {
            if (e.target.readOnly) return;  // redirect-locked: nothing to choose
            activeServiceInput = e.target;
            renderGlobalDropdown('');
            updateGlobalDropdownPosition();
        }
    });

    domainsBody.addEventListener('click', (e) => {
        if (e.target.classList.contains('service-input')) {
            activeServiceInput = e.target;
            renderGlobalDropdown('');
            updateGlobalDropdownPosition();
        }

        const removeBtn = e.target.closest('.remove-row-btn');
        if (removeBtn) {
            const tr = removeBtn.closest('tr');
            rowToDelete = tr;
            const domainVal = tr.querySelector('[data-key="domain"]').value || 'this record';
            confirmTitle.textContent = 'Confirm Deletion';
            confirmMsg.textContent = `Are you sure you want to delete ${domainVal}?`;
            confirmDeleteBtn.textContent = 'Delete';
            confirmAction = 'delete';
            confirmModal.classList.add('show');
        }
    });

    domainsBody.addEventListener('focusout', (e) => {
        if (e.target.classList.contains('service-input')) {
            const input = e.target;
            setTimeout(() => {
                validateServiceInput(input);
                if (activeServiceInput === input) {
                    globalDropdown.classList.remove('show');
                    activeServiceInput = null;
                }
            }, 200);
        }
    });

    domainsBody.addEventListener('keydown', (e) => {
        if (e.target.classList.contains('service-input')) {
            if (!globalDropdown.classList.contains('show')) return;

            const items = globalDropdown.querySelectorAll('.dropdown-item');
            if (items.length === 0) return;

            if (e.key === 'ArrowDown') {
                e.preventDefault();
                highlightedServiceIndex = (highlightedServiceIndex + 1) % items.length;
                updateDropdownHighlight(items);
            } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                highlightedServiceIndex = (highlightedServiceIndex - 1 + items.length) % items.length;
                updateDropdownHighlight(items);
            } else if (e.key === 'Enter') {
                e.preventDefault();
                if (highlightedServiceIndex >= 0 && highlightedServiceIndex < items.length) {
                    items[highlightedServiceIndex].dispatchEvent(new MouseEvent('mousedown'));
                } else if (items.length > 0) {
                    items[0].dispatchEvent(new MouseEvent('mousedown'));
                }
            } else if (e.key === 'Escape') {
                globalDropdown.classList.remove('show');
                activeServiceInput = null;
            }
        }
    });

    function validateServiceInput(input) {
        const tr = input.closest('tr');
        const id = tr.dataset.id;
        const val = input.value.trim();

        if (allServices.length > 0 && !allServices.includes(val)) {
            input.value = '';
            updateDomainField(id, 'service_name', '', tr);
            showToast('Please select a valid service from the list', 'danger');
        }
        const domainObj = allDomains.find(d => d._id === id);
        refreshRowUnsavedState(tr, domainObj);
        refreshUnsavedUI();
    }


    function refreshRowUnsavedState(tr, domainObj) {
        if (!domainObj) return;
        const currentState = JSON.stringify(getCleanPayload(domainObj));
        if (domainObj._original && currentState === domainObj._original) {
            tr.classList.remove('row-unsaved');
        } else {
            tr.classList.add('row-unsaved');
        }
    }

    async function loadDomains() {
        try {
            const response = await fetch('/dm-api/domains');
            const data = await response.json();
            // Assign unique IDs for reactive tracking and calculate root domain
            allDomains = data.map(d => {
                const obj = {
                    ...d,
                    _id: crypto.randomUUID(),
                    _root_domain: getRootDomain(d.domain)
                };
                obj._original = JSON.stringify(getCleanPayload(obj));
                return obj;
            });
            updateRootColors();
            // Store a "pristine" copy of the data (values only, no internal IDs)
            pristineData = JSON.stringify(allDomains.map(getCleanPayload));
            applyFilterAndSort();
            refreshUnsavedUI();
        } catch (error) {
            showToast('Error loading domains', 'danger');
        }
    }

    async function loadServices() {
        try {
            const response = await fetch('/dm-api/services');
            allServices = await response.json();
        } catch (error) {
            console.error('Error loading services:', error);
        }
    }

    function applyFilterAndSort() {
        const searchTerm = searchInput.value.toLowerCase();

        let filtered = allDomains.filter(domain => {
            return Object.values(domain).some(val =>
                String(val).toLowerCase().includes(searchTerm)
            );
        });

        if (currentSort.column) {
            filtered.sort((a, b) => {
                let valA = a[currentSort.column];
                let valB = b[currentSort.column];

                if (currentSort.column === '_status') {
                    const statusOrder = { 'invalid': 0, 'loading': 1, 'valid': 2, null: 3, undefined: 3 };
                    valA = statusOrder[valA] !== undefined ? statusOrder[valA] : 3;
                    valB = statusOrder[valB] !== undefined ? statusOrder[valB] : 3;
                } else {
                    valA = valA || '';
                    valB = valB || '';
                }

                if (!isNaN(valA) && !isNaN(valB) && valA !== '' && valB !== '' && typeof valA !== 'string' && typeof valB !== 'string') {
                    return currentSort.direction === 'asc' ? valA - valB : valB - valA;
                }

                return currentSort.direction === 'asc'
                    ? String(valA).localeCompare(String(valB))
                    : String(valB).localeCompare(String(valA));
            });
        }

        renderTable(filtered);
    }

    function renderTable(data) {
        domainsBody.innerHTML = '';
        const fragment = document.createDocumentFragment();
        data.forEach(domain => {
            if (domain.enabled !== false && domain.service_name !== 'dashboard') {
                const tr = addRow(domain, false); // false = don't append, just return
                fragment.appendChild(tr);
            }
        });
        domainsBody.appendChild(fragment);
        renderSystemTable();
        renderDeletedTable();
    }

    function renderSystemTable() {
        if (!systemDomainBody) return;
        systemDomainBody.innerHTML = '';
        const systemDomainObj = allDomains.find(d => d.enabled !== false && d.service_name === 'dashboard');
        if (systemDomainObj) {
            const tr = addSystemRow(systemDomainObj);
            systemDomainBody.appendChild(tr);
        }
    }

    function addSystemRow(data) {
        const id = data._id;
        const tr = document.createElement('tr');
        tr.classList.add('row-dashboard');
        if (data._unsaved) tr.classList.add('row-unsaved');
        tr.dataset.id = id;

        let statusHtml = '';
        if (data._status === 'loading') {
            statusHtml = '<i data-lucide="loader-2" class="animate-spin icon-status-loading"></i>';
        } else if (data._status === 'valid') {
            statusHtml = '<i data-lucide="check-circle" class="icon-status-valid"></i>';
        } else if (data._status === 'invalid') {
            const errors = data._validation_errors || [];
            statusHtml = `<i data-lucide="x-circle" class="icon-status-invalid" title="${escapeHtml(errors.join('\n'))}"></i>`;
            tr.classList.add('row-error');
        } else {
            statusHtml = '<i data-lucide="help-circle" class="icon-status-pending" title="Not validated"></i>';
        }

        tr.innerHTML = `
            <td class="check-status-cell cell-center" data-label="Valid">${statusHtml}</td>
            <td data-label="Domain"><input type="text" readonly class="data-input" data-key="domain" value="${escapeHtml(data.domain || '')}" placeholder="dashboard.example.com"></td>
            <td data-label="Anubis Subdomain"><input type="text" class="data-input" data-key="anubis_subdomain" value="${escapeHtml(data.anubis_subdomain || '')}" placeholder="anubis"></td>
            <td data-label="Rate"><input type="text" class="data-input" data-key="rate" value="${escapeHtml(data.rate || '')}" placeholder="${defaultRateAvg}"></td>
            <td data-label="Burst"><input type="text" class="data-input" data-key="burst" value="${escapeHtml(data.burst || '')}" placeholder="${defaultRateBurst}"></td>
            <td data-label="Concurrency"><input type="text" class="data-input" data-key="concurrency" value="${escapeHtml(data.concurrency || '')}" placeholder="${defaultConcurrency}"></td>
            <td data-label="Role" class="cell-center-middle">
                <span class="badge badge-system">
                    <i data-lucide="lock" class="icon-lock-sm"></i> Dashboard Domain
                </span>
            </td>
        `;

        if (window.lucide) lucide.createIcons({ root: tr });
        return tr;
    }


    function renderDeletedTable() {
        if (!deletedDomainsBody) return;
        deletedDomainsBody.innerHTML = '';
        const deleted = allDomains.filter(d => d.enabled === false);

        if (deleted.length === 0) {
            // Optional: Hide section or show message
        }

        deleted.forEach(data => {
            const tr = document.createElement('tr');
            const root = data._root_domain || '-';

            tr.innerHTML = `
                <td></td>
                <td class="root-domain-cell" data-label="Root Domain">${escapeHtml(root)}</td>
                <td data-label="Domain"><input type="text" class="data-input" value="${escapeHtml(data.domain || '')}" disabled></td>
                <td data-label="Redirection"><input type="text" class="data-input" value="${escapeHtml(data.redirection || '')}" disabled></td>
                <td data-label="Service"><input type="text" class="data-input" value="${escapeHtml(data.service_name || '')}" disabled></td>
                <td data-label="Anubis Subdomain"><input type="text" class="data-input" value="${escapeHtml(data.anubis_subdomain || '')}" disabled></td>
                <td data-label="Rate"><input type="text" class="data-input" value="${escapeHtml(data.rate || '')}" disabled></td>
                <td data-label="Burst"><input type="text" class="data-input" value="${escapeHtml(data.burst || '')}" disabled></td>
                <td data-label="Concurrency"><input type="text" class="data-input" value="${escapeHtml(data.concurrency || '')}" disabled></td>
                <td>
                    <div class="flex-center-compact">
                        <button class="btn btn-success btn-xs btn-compact restore-row-btn" title="Restore record">
                            <i data-lucide="rotate-ccw"></i>
                        </button>
                        <button class="btn btn-danger btn-xs btn-compact permanent-delete-btn" title="Delete permanently">
                            <i data-lucide="trash-2"></i>
                        </button>
                    </div>
                </td>
            `;

            tr.dataset.id = data._id; // Ensure ID is preserved for identification

            tr.querySelector('.restore-row-btn').addEventListener('click', () => {
                // Find index in allDomains
                const idx = allDomains.findIndex(d => d._id === data._id);
                if (idx !== -1) {
                    // Remove from current position and move to end
                    const [restored] = allDomains.splice(idx, 1);
                    restored.enabled = true;
                    allDomains.push(restored);
                }
                updateRootColors();
                applyFilterAndSort();
                refreshUnsavedUI();

                // Scroll to the newly restored row in the main table
                setTimeout(() => {
                    const restoredRow = domainsBody.querySelector(`tr[data-id="${data._id}"]`);
                    if (restoredRow) {
                        restoredRow.scrollIntoView({ behavior: 'smooth', block: 'center' });
                        // Add pulse effect
                        restoredRow.classList.add('row-restore-pulse');
                        // Remove class after animation to clean up
                        setTimeout(() => restoredRow.classList.remove('row-restore-pulse'), 1000);
                    }
                }, 100);
            });

            tr.querySelector('.permanent-delete-btn').addEventListener('click', () => {
                rowToDelete = tr;
                confirmAction = 'permanent-delete';
                confirmTitle.textContent = 'Permanent Deletion';
                confirmMsg.textContent = `Are you sure you want to PERMANENTLY delete ${(data.domain || 'this record')}? This cannot be undone.`;
                confirmDeleteBtn.textContent = 'Delete Forever';
                confirmDeleteBtn.className = 'btn btn-danger';
                confirmModal.classList.add('show');
            });

            deletedDomainsBody.appendChild(tr);
            if (window.lucide) lucide.createIcons({ root: tr });
        });
    }

    function addRow(data = {}, position = 'bottom') {
        const id = data._id || crypto.randomUUID();
        if (!data._id) {
            // New row added via UI
            const newDomain = {
                _id: id,
                domain: data.domain || '',
                redirection: data.redirection || '',
                service_name: data.service_name || '',
                anubis_subdomain: data.anubis_subdomain || '',
                rate: data.rate || '',
                burst: data.burst || '',
                concurrency: data.concurrency || '',
                _root_domain: getRootDomain(data.domain || ''),
                enabled: true,
                _unsaved: true // Mark as unsaved
            };
            if (position === 'top') {
                allDomains.unshift(newDomain);
            } else {
                allDomains.push(newDomain);
            }
            refreshUnsavedUI();
        }

        const tr = document.createElement('tr');
        if (!data._id || data._unsaved) tr.classList.add('row-unsaved');
        if (data.service_name === 'dashboard') tr.classList.add('row-dashboard');
        tr.dataset.id = id;
        const root = data._root_domain || getRootDomain(data.domain);
        tr.style.backgroundColor = getColorForRoot(root);

        let statusHtml = '';
        if (data._status === 'loading') {
            statusHtml = '<i data-lucide="loader-2" class="animate-spin icon-status-loading"></i>';
        } else if (data._status === 'valid') {
            statusHtml = '<i data-lucide="check-circle" class="icon-status-valid"></i>';
        } else if (data._status === 'invalid') {
            const errors = data._validation_errors || [];
            statusHtml = `<i data-lucide="x-circle" class="icon-status-invalid" title="${escapeHtml(errors.join('\n'))}"></i>`;
            tr.classList.add('row-error');
        } else {
            statusHtml = '<i data-lucide="help-circle" class="icon-status-pending" title="Not validated"></i>';
        }

        tr.innerHTML = `
            <td class="check-status-cell cell-center" data-label="Valid">${statusHtml}</td>
            <td class="root-domain-cell" data-label="Root Domain">${escapeHtml(root) || '-'}</td>
            <td data-label="Domain"><input type="text" class="data-input" data-key="domain" value="${escapeHtml(data.domain || '')}" placeholder="example.com"></td>
            <td data-label="Redirection"><input type="text" class="data-input" data-key="redirection" value="${escapeHtml(data.redirection || '')}" placeholder="www.example.com"></td>
            <td data-label="Service">
                <input type="text" class="data-input service-input" data-key="service_name" value="${escapeHtml(data.service_name || '')}" placeholder="Type or select service" autocomplete="off">
            </td>
            <td data-label="Anubis Subdomain"><input type="text" class="data-input" data-key="anubis_subdomain" value="${escapeHtml(data.anubis_subdomain || '')}" placeholder="anubis"></td>
            <td data-label="Rate"><input type="text" class="data-input" data-key="rate" value="${escapeHtml(data.rate || '')}" placeholder="${defaultRateAvg}"></td>
            <td data-label="Burst"><input type="text" class="data-input" data-key="burst" value="${escapeHtml(data.burst || '')}" placeholder="${defaultRateBurst}"></td>
            <td data-label="Concurrency"><input type="text" class="data-input" data-key="concurrency" value="${escapeHtml(data.concurrency || '')}" placeholder="${defaultConcurrency}"></td>
            <td>
                <button class="btn btn-danger btn-sm remove-row-btn" title="Delete record">
                    <i data-lucide="trash-2"></i>
                </button>
            </td>
        `;

        if (window.lucide) lucide.createIcons({ root: tr });

        // Apply the redirection ⇄ service coupling on freshly rendered rows
        syncServiceLock(tr.querySelector('input[data-key="service_name"]'));

        if (position === 'top') {
            domainsBody.prepend(tr);
        } else if (position === 'bottom') {
            domainsBody.appendChild(tr);
        }
        // If position is anything else (like false), we don't append, just return
        return tr;
    }

    async function validateAllRows() {
        const mainRows = Array.from(domainsBody.querySelectorAll('tr'));
        const systemRows = systemDomainBody ? Array.from(systemDomainBody.querySelectorAll('tr')) : [];
        const rows = [...systemRows, ...mainRows];
        let allValid = true;
        let globalErrors = [];

        // 1. Pre-calculate duplicates across only ENABLED domains
        const domainCounts = {};
        allDomains.forEach(d => {
            if (d.enabled !== false) {
                const dom = (d.domain || '').trim().toLowerCase();
                if (dom) domainCounts[dom] = (domainCounts[dom] || 0) + 1;
            }
        });

        const rowsToValidate = rows.filter(row => {
            const domainInput = row.querySelector('input[data-key="domain"]');
            const serviceInput = row.querySelector('input[data-key="service_name"]');
            const redirectionInput = row.querySelector('input[data-key="redirection"]');
            const anubisInput = row.querySelector('input[data-key="anubis_subdomain"]');
            return (domainInput && domainInput.value.trim() !== '') ||
                (serviceInput && serviceInput.value.trim() !== '') ||
                (redirectionInput && redirectionInput.value.trim() !== '') ||
                (anubisInput && anubisInput.value.trim() !== '') ||
                row.closest('tbody').id === 'system-domain-body';
        });

        if (rowsToValidate.length === 0) {
            return { isValid: true, errors: [] };
        }

        // 2. Local checks (duplicates, mandatory fields) + show spinners
        const rowMeta = [];  // [{row, domain, redirection, serviceName, anubisSubdomain, domainId, rowLabel, localError}]

        rowsToValidate.forEach((row, index) => {
            const domainInput = row.querySelector('input[data-key="domain"]');
            const redirectionInput = row.querySelector('input[data-key="redirection"]');
            const serviceInput = row.querySelector('input[data-key="service_name"]');
            const statusCell = row.querySelector('.check-status-cell');

            const domainId = row.dataset.id;
            const domainObj = allDomains.find(d => d._id === domainId);

            const domain = domainInput ? domainInput.value.trim().toLowerCase() : '';
            const redirection = redirectionInput ? redirectionInput.value.trim() : (domainObj ? domainObj.redirection : '');
            const serviceName = serviceInput ? serviceInput.value.trim() : (domainObj ? domainObj.service_name : '');
            const anubisSubdomain = row.querySelector('input[data-key="anubis_subdomain"]')?.value.trim() || '';

            const rowLabel = domain || `Row ${index + 1}`;


            // Show loading spinner
            if (statusCell) {
                statusCell.innerHTML = '<i data-lucide="loader-2" class="animate-spin icon-status-loading"></i>';
                if (window.lucide) lucide.createIcons({ root: statusCell });
            }
            if (domainObj) domainObj._status = 'loading';

            // Clear previous errors
            row.classList.remove('row-error');
            row.querySelectorAll('.input-error').forEach(el => el.classList.remove('input-error'));

            // Basic mandatory + duplicate check
            let localErrors = [];
            if (!domain) {
                localErrors.push(`${rowLabel}: Domain is required`);
                globalErrors.push(`${rowLabel} (Domain): Required`);
                if (domainInput) domainInput.classList.add('input-error');
            } else if (domainCounts[domain] > 1) {
                localErrors.push(`${rowLabel}: Duplicate domain detected`);
                globalErrors.push(`${rowLabel} (Domain): Duplicate detected`);
                if (domainInput) domainInput.classList.add('input-error');
            }

            if (!serviceName) {
                localErrors.push(`${rowLabel}: Service is required`);
                globalErrors.push(`${rowLabel} (Service): Required`);
                if (serviceInput) serviceInput.classList.add('input-error');
            }

            if (localErrors.length > 0) {
                if (statusCell) {
                    statusCell.innerHTML = `<i data-lucide="x-circle" class="icon-status-invalid" title="${localErrors.join('\n')}"></i>`;
                    if (window.lucide) lucide.createIcons({ root: statusCell });
                }
                row.classList.add('row-error');
                if (domainObj) { domainObj._status = 'invalid'; domainObj._validation_errors = localErrors; }
                allValid = false;
            }

            rowMeta.push({ row, domain, redirection, serviceName, anubisSubdomain, domainId, rowLabel, domainObj, localErrors });
        });

        // 3. Single batch request for all rows that passed local checks
        const batchEntries = rowMeta
            .filter(m => m.localErrors.length === 0)
            .map(m => ({ domain: m.domain, redirection: m.redirection, service_name: m.serviceName, anubis_subdomain: m.anubisSubdomain }));

        if (batchEntries.length === 0) {
            return { isValid: allValid, errors: globalErrors };
        }

        let batchResults;
        try {
            const response = await fetch('/dm-api/check-domains-batch', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken },
                body: JSON.stringify(batchEntries)
            });
            if (!response.ok) throw new Error(`HTTP error! status: ${response.status}`);
            batchResults = await response.json();
        } catch (err) {
            console.error('Batch validation failed', err);
            // Graceful degradation: mark all pending rows as failed
            rowMeta.filter(m => m.localErrors.length === 0).forEach(m => {
                const statusCell = m.row.querySelector('.check-status-cell');
                if (statusCell) {
                    statusCell.innerHTML = '<i data-lucide="help-circle" class="icon-status-failed" title="Check failed"></i>';
                    if (window.lucide) lucide.createIcons({ root: statusCell });
                }
                globalErrors.push(`${m.rowLabel}: Batch resolution check failed (${err.message})`);
            });
            allValid = false;
            return { isValid: allValid, errors: globalErrors };
        }

        // 4. Apply batch results back to each row (same order as batchEntries)
        let batchIdx = 0;
        rowMeta.forEach(m => {
            if (m.localErrors.length > 0) return;  // already handled above

            const data = batchResults[batchIdx++];
            const row = m.row;
            const statusCell = row.querySelector('.check-status-cell');
            const domainInput = row.querySelector('input[data-key="domain"]');
            const redirectionInput = row.querySelector('input[data-key="redirection"]');
            const serviceInput = row.querySelector('input[data-key="service_name"]');

            let tooltip = [];
            let isError = false;

            if (data.domain.status === 'mismatch' || data.domain.status === 'error') {
                const msg = data.domain.message || `Domain IP Mismatch`;
                tooltip.push(msg);
                globalErrors.push(`${m.rowLabel} (Domain): ${msg}`);
                if (domainInput) domainInput.classList.add('input-error');
                isError = true;
            }

            if (data.redirection.status === 'mismatch' || data.redirection.status === 'error') {
                const msg = data.redirection.message || `Redirection IP Mismatch`;
                tooltip.push(msg);
                globalErrors.push(`${m.rowLabel} (Redirection): ${msg}`);
                if (redirectionInput) redirectionInput.classList.add('input-error');
                isError = true;
            }

            if (data.service.status === 'missing' || data.service.status === 'error') {
                tooltip.push('Service validation failed');
                globalErrors.push(`${m.rowLabel} (Service): Service validation failed`);
                if (serviceInput) serviceInput.classList.add('input-error');
                isError = true;
            }

            if (data.anubis.status === 'mismatch' || data.anubis.status === 'error') {
                const msg = data.anubis.message || `Anubis DNS Mismatch`;
                tooltip.push(msg);
                globalErrors.push(`${m.rowLabel} (Anubis): ${msg}`);
                const anubisInput = row.querySelector('input[data-key="anubis_subdomain"]');
                if (anubisInput) anubisInput.classList.add('input-error');
                isError = true;
            }

            if (isError || data.status === 'mismatch') {
                if (statusCell) {
                    statusCell.innerHTML = `<i data-lucide="x-circle" class="icon-status-invalid" title="${tooltip.join('\n')}"></i>`;
                }
                row.classList.add('row-error');
                if (m.domainObj) { m.domainObj._status = 'invalid'; m.domainObj._validation_errors = tooltip; }
                allValid = false;
            } else {
                if (statusCell) {
                    statusCell.innerHTML = '<i data-lucide="check-circle" class="icon-status-valid-alt"></i>';
                }
                if (m.domainObj) m.domainObj._status = 'valid';
            }
            if (statusCell && window.lucide) lucide.createIcons({ root: statusCell });
        });

        return { isValid: allValid, errors: globalErrors };
    }


    function determinePostSaveAction(oldDataStr, newDataStr) {
        if (!oldDataStr || !newDataStr) return 'restart'; // Failsafe

        try {
            const oldData = JSON.parse(oldDataStr);
            const newData = JSON.parse(newDataStr);

            // A soft restart is required if any structural changes occurred (new domains, removed domains, or Anubis changes).
            // This is because new Anubis containers need to be created/removed via docker compose.
            const getStructuralConfigs = (data) => {
                return data
                    .filter(d => Boolean(d.enabled) && Boolean(d.domain && d.domain.trim() !== ''))
                    .map(d => `${(d.domain || '').trim().toLowerCase()}|${(d.anubis_subdomain || '').trim().toLowerCase()}`)
                    .sort()
                    .join(',');
            };

            const oldStruct = getStructuralConfigs(oldData);
            const newStruct = getStructuralConfigs(newData);

            if (oldStruct !== newStruct) {
                return 'restart';
            }
        } catch (e) {
            console.error("Error parsing payload for action determination", e);
            return 'restart';
        }

        // If no Anubis-related structural changes occurred, a hot-reload is sufficient.
        return 'apply';
    }

    async function saveDomains(showSuccess = true) {
        // Disable save button and show state
        saveBtn.disabled = true;
        const originalText = saveBtn.innerHTML;
        saveBtn.innerHTML = '<i data-lucide="loader-2" class="animate-spin"></i> Validating...';
        if (window.lucide) lucide.createIcons({ root: saveBtn });

        const { isValid, errors } = await validateAllRows();

        if (!isValid) {
            showToast('Cannot save: some records are invalid. Please check the highlighted fields.', 'danger', true, errors);
            saveBtn.innerHTML = originalText;
            if (window.lucide) lucide.createIcons({ root: saveBtn });
            saveBtn.disabled = false;
            return;
        }

        saveBtn.innerHTML = '<i data-lucide="loader-2" class="animate-spin"></i> Saving...';
        if (window.lucide) lucide.createIcons({ root: saveBtn });

        // Strip internal IDs and temporary fields before saving and filter empty domains
        const payload = allDomains
            .filter(d => d.domain && d.domain.trim() !== '' && d.service_name && d.service_name.trim() !== '')
            .map(getCleanPayload);

        try {
            const response = await fetch('/dm-api/domains', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': csrfToken
                },
                body: JSON.stringify(payload)
            });
            if (response.ok) {
                if (showSuccess) showToast('Changes saved successfully');

                // Update original state and clear unsaved flag for all rows
                allDomains.forEach(d => {
                    if (d.domain && d.domain.trim() !== '') {
                        d._original = JSON.stringify(getCleanPayload(d));
                        d._unsaved = false;
                    }
                });

                // Determine if an action is required before we update state
                const currentPayloadStr = JSON.stringify(payload);
                const actionRequired = currentPayloadStr !== pristineData
                    ? determinePostSaveAction(pristineData, currentPayloadStr)
                    : null;

                // Update pristineData immediately so refreshUnsavedUI knows there are no unsaved changes
                pristineData = currentPayloadStr;

                // Force UI to clear all unsaved highlights and hide the unsaved banner
                clearUnsavedChanges();

                // Now it is safe to display the post-save banners without being suppressed
                if (actionRequired) {
                    updateDeployUI(actionRequired);
                }
            } else {
                const result = await parseJsonSafe(response);

                // Expired session/CSRF or a dashboard mid-restart: the save
                // did not happen — say so explicitly instead of a generic
                // auto-dismissing "Error saving changes".
                if (showSaveFailureToast(response)) {
                    saveBtn.disabled = false;
                    return;
                }
                const details = (result && result.errors) || [];

                // Map per-row server errors (e.g. "[bad-domain.com] Invalid ...")
                // back onto the matching table rows.
                details.forEach(err => {
                    const match = err.match(/^\[([^\]]+)\]/);
                    if (!match) return;
                    const errDomain = match[1].trim().toLowerCase();
                    document.querySelectorAll('#domains-body tr, #deleted-domains-body tr').forEach(row => {
                        const domainInput = row.querySelector('input[data-key="domain"]');
                        if (domainInput && domainInput.value.trim().toLowerCase() === errDomain) {
                            row.classList.add('row-error');
                            domainInput.classList.add('input-error');
                        }
                    });
                });

                if (details.length > 0) {
                    showToast((result && result.message) || 'Error saving changes', 'danger', true, details);
                } else {
                    showToast((result && result.message) || 'Error saving changes', 'danger');
                }
                saveBtn.disabled = false;
            }
        } catch (error) {
            showToast('Network error', 'danger');
            saveBtn.disabled = false;
        } finally {
            saveBtn.innerHTML = originalText;
            if (window.lucide) lucide.createIcons({ root: saveBtn });
        }
    }

    saveBtn.addEventListener('click', () => saveDomains(true));

    // Initialize group style selector
    const groupStyleSelect = document.getElementById('group-style-select');
    if (groupStyleSelect) {
        const initialStyle = localStorage.getItem('group-style') || 'vibrant';
        groupStyleSelect.value = initialStyle;

        groupStyleSelect.addEventListener('change', () => {
            const selected = groupStyleSelect.value;
            localStorage.setItem('group-style', selected);

            // Re-generate styles and update table rows
            updateRootColors();

            // Refresh colors on all rows in DOM
            document.querySelectorAll('#domains-body tr').forEach(row => {
                const rootCell = row.querySelector('.root-domain-cell');
                if (rootCell) {
                    const r = rootCell.textContent;
                    row.style.backgroundColor = getColorForRoot(r);
                }
            });
        });
    }

    checkBtn.addEventListener('click', async () => {
        const originalText = checkBtn.innerHTML;
        checkBtn.disabled = true;
        checkBtn.innerHTML = '<i data-lucide="loader-2" class="animate-spin"></i> Validating...';
        if (window.lucide) lucide.createIcons({ root: checkBtn });

        const { isValid, errors } = await validateAllRows();

        if (!isValid) {
            showToast('Validation failed: some records have issues. Please check the highlighted fields.', 'danger', true, errors);
        } else {
            showToast('All records validated successfully', 'success');
        }

        checkBtn.innerHTML = originalText;
        if (window.lucide) lucide.createIcons({ root: checkBtn });
        checkBtn.disabled = false;
    });

    exportBtn.addEventListener('click', () => {
        // Headers matching the CSV structure in the backend
        const headers = ['domain', 'redirection', 'service_name', 'anubis_subdomain', 'rate', 'burst', 'concurrency'];
        const csvContent = "# " + headers.join(', ') + "\n\n"
            + allDomains.map(d => {
                let rowData = headers.map(header => csvEscape(d[header] || '')).join(',');
                if (d.enabled === false) {
                    return '# ' + rowData;
                }
                return rowData;
            }).join('\n');

        const encodedUri = "data:text/csv;charset=utf-8," + encodeURIComponent(csvContent);
        const link = document.createElement("a");
        link.setAttribute("href", encodedUri);
        link.setAttribute("download", `${stackDomain}-domains.csv`);
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
    });

    deployBtn.addEventListener('click', () => {
        rowToDelete = null;
        if (pendingAction === 'restart') {
            confirmTitle.textContent = 'Confirm Soft Restart';
            confirmMsg.textContent = 'This will regenerate config and deploy new/removed Anubis containers. Existing services will NOT be stopped or recreated.';
            confirmDeleteBtn.textContent = 'Soft Restart';
            confirmDeleteBtn.className = 'btn btn-danger';
            confirmAction = 'restart';
        } else {
            confirmTitle.textContent = 'Hot Reload (Zero Downtime)';
            confirmMsg.textContent = 'This will regenerate the Traefik dynamic config and apply it in-place. No containers will be stopped — traffic continues uninterrupted.\n\nUse this for: changing rate limits, concurrencies, or editing existing traffic rules.';
            confirmDeleteBtn.textContent = 'Apply';
            confirmDeleteBtn.className = 'btn btn-apply';
            confirmAction = 'apply-config';
        }
        confirmModal.classList.add('show');
    });


    let confirmAction = 'delete'; // 'delete', 'restart', 'apply-config', or 'permanent-delete'

    confirmDeleteBtn.addEventListener('click', () => {
        if (confirmAction === 'delete') {
            if (rowToDelete) {
                const id = rowToDelete.dataset.id;
                const domainObj = allDomains.find(d => d._id === id);
                if (domainObj) {
                    domainObj.enabled = false; // Soft delete
                    updateRootColors();
                    applyFilterAndSort(); // Re-renders active table
                    renderDeletedTable(); // Updates deleted table
                    refreshUnsavedUI();
                }
                rowToDelete = null;
            }
            confirmModal.classList.remove('show');
        } else if (confirmAction === 'permanent-delete') {
            if (rowToDelete) {
                const id = rowToDelete.dataset.id;
                allDomains = allDomains.filter(d => d._id !== id);
                updateRootColors();
                applyFilterAndSort(); // Re-renders active table
                renderDeletedTable(); // Updates deleted table
                refreshUnsavedUI();
                rowToDelete = null;
            }
            confirmModal.classList.remove('show');
            // Reset state
            confirmDeleteBtn.textContent = 'Delete';
            confirmAction = 'delete';
        } else if (confirmAction === 'restart') {
            confirmModal.classList.remove('show');
            initiateStream(
                `/dm-api/restart-stream`,
                'Soft Restart Progress',
                '✅ Soft restart completed successfully.'
            );
        } else if (confirmAction === 'apply-config') {
            confirmModal.classList.remove('show');
            initiateStream(
                `/dm-api/apply-config-stream`,
                'Hot Reload — Zero Downtime',
                '✅ Config applied. Traefik is hot-reloading the new rules.'
            );
        }
    });



    // Keep backward-compatible alias
    function initiateRestart() {
        initiateStream(
            `/dm-api/restart-stream`,
            'Soft Restart Progress',
            '✅ Soft restart completed successfully.'
        );
    }

    closeModalBtn.addEventListener('click', () => {
        restartModal.classList.remove('show');
    });

    cancelDeleteBtn.addEventListener('click', () => {
        rowToDelete = null;
        confirmModal.classList.remove('show');
        // Reset state
        confirmAction = 'delete';
        confirmDeleteBtn.textContent = 'Delete';
        confirmDeleteBtn.className = 'btn btn-danger';
    });

    const addRowTopBtn = document.getElementById('add-row-top-btn');
    if (addRowTopBtn) {
        addRowTopBtn.addEventListener('click', () => {
            const tr = addRow({}, 'top');
            const firstInput = tr.querySelector('input');
            if (firstInput) firstInput.focus();
        });
    }

    addRowBtn.addEventListener('click', () => {
        const tr = addRow({}, 'bottom'); // addRow appends by default
        const firstInput = tr.querySelector('input');
        if (firstInput) {
            firstInput.focus();
            tr.scrollIntoView({ behavior: 'smooth', block: 'center' });
        }
    });

    // Old search listener removed in favor of debounced one above


    sortableHeaders.forEach(header => {
        header.addEventListener('click', () => {
            const column = header.dataset.sort;
            if (currentSort.column === column) {
                currentSort.direction = currentSort.direction === 'asc' ? 'desc' : 'asc';
            } else {
                currentSort.column = column;
                currentSort.direction = 'asc';
            }

            sortableHeaders.forEach(h => h.classList.remove('asc', 'desc'));
            header.classList.add(currentSort.direction);

            applyFilterAndSort();
        });
    });

    function updateDeployUI(action) {
        pendingAction = action;

        if (action === 'restart') {
            deployNotificationText.textContent = 'Structural changes detected. Click "Deploy Changes" for a Soft Restart.';
            deployNotificationIcon.dataset.lucide = 'alert-triangle';
            deployBtn.title = "Soft Restart: Required for adding/removing domains or Anubis updates.";
            deployNotification.classList.add('is-restart');
            deployBtn.classList.add('is-restart');
        } else {
            deployNotificationText.textContent = 'Routing changes saved. Click "Deploy Changes" for a Hot Reload (Zero Downtime).';
            deployNotificationIcon.dataset.lucide = 'zap';
            deployBtn.title = "Hot Reload: Zero-downtime config update.";
            deployNotification.classList.remove('is-restart');
            deployBtn.classList.remove('is-restart');
        }

        if (window.lucide) lucide.createIcons({ root: deployNotification });

        // Only show notification if not currently showing unsaved changes (priority to unsaved)
        if (!unsavedNotification.classList.contains('show')) {
            deployNotification.classList.add('show');
            document.body.classList.add('has-notification');
        }

        deployBtn.classList.add('btn-deploy-needed');
        deployBtn.disabled = false;
    }

    // Help Modal Event Listeners
    if (helpBtn && helpModal) {
        helpBtn.addEventListener('click', () => {
            helpModal.classList.add('show');
            if (window.lucide) lucide.createIcons({ root: helpModal });
        });

        const closeHelp = () => helpModal.classList.remove('show');
        if (closeHelpBtn) closeHelpBtn.addEventListener('click', closeHelp);
        if (closeHelpFooterBtn) closeHelpFooterBtn.addEventListener('click', closeHelp);

        // Close on clicking overlay
        helpModal.addEventListener('click', (e) => {
            if (e.target === helpModal) closeHelp();
        });
    }

    function refreshUnsavedUI() {
        const payload = allDomains
            .filter(d => d.domain && d.domain.trim() !== '' && d.service_name && d.service_name.trim() !== '')
            .map(getCleanPayload);

        const hasDataChanges = JSON.stringify(payload) !== pristineData;
        const hasUnsavedRows = document.querySelectorAll('.row-unsaved').length > 0;
        const hasChanges = hasDataChanges || hasUnsavedRows;

        if (hasChanges) {
            unsavedNotification.classList.add('show');
            deployNotification.classList.remove('show');
            document.body.classList.add('has-notification');
            saveBtn.classList.add('btn-save-needed');
            saveBtn.disabled = false;
        } else {
            unsavedNotification.classList.remove('show');
            saveBtn.classList.remove('btn-save-needed');
            saveBtn.disabled = true;
            // Banner is gone, so if no other notification, remove the margin
            if (!deployNotification.classList.contains('show')) {
                document.body.classList.remove('has-notification');
            }
        }
    }

    // Deprecated in favor of refreshUnsavedUI
    function markUnsavedChanges() { refreshUnsavedUI(); }
    function clearUnsavedChanges() {
        // Force reset
        document.querySelectorAll('.row-unsaved').forEach(row => row.classList.remove('row-unsaved'));
        refreshUnsavedUI();
    }
    function renderGlobalDropdown(filter = '') {
        if (!activeServiceInput) return;

        // Redirection ⇄ service coupling: a row with a redirection target is
        // redirect-only (the pseudo-service is the only choice, typed filter
        // ignored); a row without one has a backend, so the pseudo-service is
        // not offered at all.
        const row = activeServiceInput.closest('tr');
        const redirectionInput = row ? row.querySelector('input[data-key="redirection"]') : null;
        const isRedirectOnly = !!(redirectionInput && redirectionInput.value.trim() !== '');
        const pool = isRedirectOnly
            ? [...SPECIAL_SERVICES]
            : allServices.filter(s => !SPECIAL_SERVICES.has(s.toLowerCase()));
        const filtered = pool.filter(s => s.toLowerCase().includes(filter.toLowerCase()));
        globalDropdown.innerHTML = '';

        if (filtered.length === 0) {
            globalDropdown.classList.remove('show');
            return;
        }

        if (isRedirectOnly) {
            const hint = document.createElement('div');
            hint.className = 'dropdown-hint';
            hint.textContent = 'redirection set — only "redirect" applies';
            globalDropdown.appendChild(hint);
        }

        // Clamp index if filtered list changed
        if (highlightedServiceIndex >= filtered.length) highlightedServiceIndex = filtered.length - 1;
        if (highlightedServiceIndex < 0 && filtered.length > 0 && filter) highlightedServiceIndex = 0;

        // Special pseudo-services (e.g. 'redirect' — no backend) pinned to the
        // top and styled distinctly, so they never blend into real services.
        const specials = filtered.filter(s => SPECIAL_SERVICES.has(s.toLowerCase()));
        const real = filtered.filter(s => !SPECIAL_SERVICES.has(s.toLowerCase()));
        const ordered = [...specials, ...real];

        ordered.forEach((service, index) => {
            const item = document.createElement('div');
            const isSpecial = SPECIAL_SERVICES.has(service.toLowerCase());
            item.className = 'dropdown-item';
            if (isSpecial) item.classList.add('special');
            if (index === highlightedServiceIndex) item.classList.add('selected');

            if (isSpecial) {
                const icon = document.createElement('span');
                icon.className = 'special-icon';
                icon.textContent = '⤷';
                item.appendChild(icon);
                const label = document.createElement('span');
                label.textContent = ` ${service}`;
                item.appendChild(label);
                const hint = document.createElement('span');
                hint.className = 'special-hint';
                hint.textContent = 'no backend';
                item.appendChild(hint);
            } else {
                item.textContent = service;
            }

            // Use mousedown to ensure it fires before blur
            item.addEventListener('mousedown', (e) => {
                e.preventDefault(); // Prevent focus loss immediately
                activeServiceInput.value = service;
                activeServiceInput.classList.toggle('service-redirect', service.toLowerCase() === 'redirect');
                // Update truth and mark unsaved directly since validation is passed
                const tr = activeServiceInput.closest('tr');
                const id = tr.dataset.id;
                const domainObj = allDomains.find(d => d._id === id);
                if (domainObj) {
                    domainObj['service_name'] = service;
                    refreshRowUnsavedState(tr, domainObj);
                }
                refreshUnsavedUI();

                globalDropdown.classList.remove('show');
                activeServiceInput = null;
            });
            globalDropdown.appendChild(item);

            if (isSpecial && index === specials.length - 1 && real.length > 0) {
                const divider = document.createElement('div');
                divider.className = 'dropdown-divider';
                globalDropdown.appendChild(divider);
            }
        });

        globalDropdown.classList.add('show');
    }

    function updateGlobalDropdownPosition() {
        if (!activeServiceInput || !globalDropdown.classList.contains('show')) return;
        const rect = activeServiceInput.getBoundingClientRect();
        globalDropdown.style.top = `${rect.bottom + window.scrollY}px`;
        globalDropdown.style.left = `${rect.left + window.scrollX}px`;
        globalDropdown.style.width = `${rect.width}px`;
    }

    // Close global dropdown when clicking outside
    document.addEventListener('click', (e) => {
        if (activeServiceInput && !activeServiceInput.contains(e.target) && !globalDropdown.contains(e.target)) {
            globalDropdown.classList.remove('show');
            activeServiceInput = null;
        }
    });

    // Reposition on window resize (optional but good)
    window.addEventListener('resize', () => {
        if (globalDropdown.classList.contains('show')) {
            updateGlobalDropdownPosition();
        } else {
            activeServiceInput = null;
        }
    });

    loadDomains();
    loadServices();
});
