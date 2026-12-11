$(function () {
    'use strict';
    const isTv = !!document.getElementById('sonarr_table');
    const tableElement = $(isTv ? '#sonarr_table' : '#radarr_table');
    const table = tableElement.DataTable();
    tableElement.parent().addClass("table-responsive");
    const results = new Map();
    const selected = new Map();
    const outcomes = new Map();
    const keyOf = row => String(row.id || (isTv ? row.tvdb_id : row.tmdb_id) || row.imdb_id || row.path || row.title);
    const releaseKey = item => JSON.stringify([item.source, item.release_url || item.release_id]);
    const esc = value => String(value ?? '').replace(/[&<>"']/g, char => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    })[char]);
    let searchRun;
    let downloading = false;
    let leaving = false;

    const tvOptions = '<option value="missing">Con mancanti</option><option value="complete">Complete</option>' +
        '<option value="episodes">Episodi mancanti</option><option value="specials">Speciali mancanti</option>';
    const movieOptions = '<option value="missing">Senza file</option><option value="complete">Con file</option>';
    tableElement.closest('.dataTables_wrapper').before(
        '<div class="d-flex align-items-center gap-2 flex-wrap mb-2">' +
        '<select aria-label="Libreria" class="form-select form-select-sm w-auto" id="arr-path-filter"><option value="">Tutte le librerie</option></select>' +
        '<select aria-label="Completezza" class="form-select form-select-sm w-auto" id="arr-file-filter"><option value="">Qualsiasi completezza</option>' +
        (isTv ? tvOptions : movieOptions) + '</select>' +
        '<select aria-label="Monitoraggio" class="form-select form-select-sm w-auto" id="arr-monitor-filter">' +
        '<option value="">Qualsiasi monitoraggio</option><option value="yes">Monitorati</option><option value="no">Non monitorati</option></select>' +
        '<button class="btn btn-primary btn-sm" id="arr-release-search">Cerca nelle righe filtrate</button>' +
        '<button class="btn btn-outline-secondary btn-sm" id="arr-release-stop" disabled>Interrompi</button>' +
        '<button class="btn btn-outline-primary btn-sm" id="arr-release-selected">Selezionate (0)</button>' +
        '<span id="arr-release-progress" role="status"></span></div>');
    if (isTv) {
        $('#arr-release-progress').parent().after(
            '<p class="small text-muted">I mancanti si riferiscono agli episodi a catalogo, compresi quelli non monitorati o ancora da trasmettere.</p>');
    }
    $('body').append(
        '<div class="modal fade" id="arr-release-modal" tabindex="-1" aria-labelledby="arr-release-heading"><div class="modal-dialog modal-xl modal-dialog-scrollable"><div class="modal-content">' +
        '<div class="modal-header"><h5 class="modal-title" id="arr-release-heading"></h5><button type="button" class="btn-close" aria-label="Chiudi" data-bs-dismiss="modal"></button></div>' +
        '<div class="modal-body"></div><div class="modal-footer">' +
        '<button class="btn btn-primary" id="arr-release-download" hidden>Avvia download</button>' +
        '<button class="btn btn-secondary" data-bs-dismiss="modal">Chiudi</button></div></div></div></div>');
    const modalEl = document.getElementById('arr-release-modal');
    const modal = bootstrap.Modal.getOrCreateInstance(modalEl);
    const body = $(modalEl).find('.modal-body');
    const downloadButton = $('#arr-release-download');
    const summaryButton = $('#arr-release-selected');
    const progress = $('#arr-release-progress');
    let showingSummary = false;

    function library(row) {
        const path = String(row.path || '');
        const parent = path.slice(0, Math.max(path.lastIndexOf('/'), path.lastIndexOf('\\')));
        return (row.root_folder || parent).replace(/[\\/]+$/, '');
    }

    table.on('xhr', function (event, settings, json) {
        const select = $('#arr-path-filter');
        const previous = select.val();
        const libraries = [...new Set((json?.items || []).map(library).filter(Boolean))].sort();
        select.find('option:not(:first)').remove();
        libraries.forEach(path => select.append($('<option>').val(path).text(path)));
        select.val(libraries.includes(previous) ? previous : '');
    });
    function completeness(row, filter) {
        if (!filter) return true;
        if (!isTv) return filter === (row.has_file ? 'complete' : 'missing');
        const episodes = row.missing_episodes;
        const specials = row.missing_specials;
        if (filter === 'episodes') return episodes > 0;
        if (filter === 'specials') return specials > 0;
        if (filter === 'complete') return episodes === 0 && specials === 0;
        return episodes > 0 || specials > 0;
    }
    $.fn.dataTable.ext.search.push(function (settings, data, index) {
        if (settings.nTable !== tableElement[0]) return true;
        const row = table.row(index).data();
        const path = $('#arr-path-filter').val();
        const monitor = $('#arr-monitor-filter').val();
        return (!path || library(row) === path) && (!monitor || (monitor === 'yes') === row.monitored) &&
            completeness(row, $('#arr-file-filter').val());
    });
    $('#arr-path-filter, #arr-file-filter, #arr-monitor-filter').on('change', () => table.draw());

    function refreshRows() {
        table.rows({page: 'current'}).every(function () {
            const entry = results.get(keyOf(this.data()));
            const button = $(this.node()).find('.arr-release-result');
            button.prop('disabled', entry?.status === 'working');
            button.text({
                working: 'Ricerca…', cancelled: 'Interrotta', error: 'Errore',
                done: (entry?.items?.length || 0) + ' release'
            }[entry?.status] || 'Cerca release');
        });
    }
    table.on('draw', refreshRows);
    async function readJson(url, options) {
        const response = await fetch(url, options);
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.error || 'HTTP ' + response.status);
        return data;
    }
    async function search(rows) {
        if (searchRun || !rows.length) return;
        const run = {stopped: false, controller: null};
        searchRun = run;
        $('#arr-release-search').prop('disabled', true);
        $('#arr-release-stop').prop('disabled', false);
        let done = 0;
        progress.text('0 / ' + rows.length + ' elaborate');
        try {
            for (const row of rows) {
                if (run.stopped || leaving) break;
                const key = keyOf(row);
                const previous = results.get(key);
                results.set(key, {status: 'working'});
                refreshRows();
                const controller = new AbortController();
                run.controller = controller;
                const timer = setTimeout(() => controller.abort(), 20000);
                const params = new URLSearchParams({
                    q: row.title || '', year: row.year || '', tvdbid: row.tvdb_id || '',
                    tmdbid: row.tmdb_id || '', imdbid: row.imdb_id || ''
                });
                try {
                    const data = await readJson('/api/arr/releases/search/' + (isTv ? 'tv' : 'movie') + '?' + params,
                        {signal: controller.signal});
                    results.set(key, {status: 'done', items: data.items, errors: data.errors});
                } catch (error) {
                    const message = controller.signal.aborted ? 'Tempo di attesa esaurito.' : error.message;
                    results.set(key, run.stopped ? previous || {status: 'cancelled'} :
                        {status: 'error', items: previous?.items || [], errors: [message]});
                    // A timed-out server request can still be active. Pause the batch.
                    if (controller.signal.aborted && !run.stopped) {
                        progress.text('Ricerca sospesa dopo un timeout (' + done + ' / ' + rows.length + ').');
                        break;
                    }
                } finally {
                    clearTimeout(timer);
                    run.controller = null;
                    refreshRows();
                }
                if (!run.stopped) progress.text(++done + ' / ' + rows.length + ' elaborate');
            }
        } finally {
            searchRun = null;
            $('#arr-release-search').prop('disabled', false);
            $('#arr-release-stop').prop('disabled', true);
        }
    }

    function stop() {
        if (!searchRun) return;
        searchRun.stopped = true;
        searchRun.controller?.abort();
        $('#arr-release-stop').prop('disabled', true);
        progress.text('Ricerca interrotta. Il server può terminare la richiesta in corso.');
    }
    $('#arr-release-search').on('click', () => search(table.rows({search: 'applied'}).data().toArray()));
    $('#arr-release-stop').on('click', stop);
    window.addEventListener('pagehide', () => { leaving = true; stop(); });
    window.addEventListener('pageshow', event => {
        if (event.persisted) window.location.reload();
        else leaving = false;
    });

    function candidateLabel(item) {
        const source = item.source === 'mircrew' ? 'MIRCrew' : 'DDUnlimited';
        return '<strong>' + source + '</strong> · ' + esc(item.title_hint || item.clean_title);
    }
    function originalLink(url) {
        return /^https?:\/\//i.test(url || '') ?
            ' <a target="_blank" rel="noopener noreferrer" href="' + esc(url) + '">Apri release</a>' : '';
    }
    function updateSelected() {
        summaryButton.text('Selezionate (' + selected.size + ')');
        downloadButton.prop('disabled', downloading || !selected.size);
    }
    function showCandidates(row, entry) {
        showingSummary = false;
        downloadButton.prop('hidden', true);
        $(modalEl).find('.modal-title').text(row.title);
        const warnings = (entry.errors || []).map(error => '<div class="alert alert-warning">' + esc(error) + '</div>').join('');
        const candidates = entry.items.map((item, index) => {
            const match = item.match || {};
            const size = item.size_bytes ? (item.size_bytes / 1024 ** 3).toFixed(2) + ' GiB' : '';
            const details = [item.category_label, size, item.created_at,
                'Pertinenza testuale ' + match.score, match.matched_alias, match.matched_year, ...(match.notes || [])];
            return '<div class="border-bottom py-2"><label><input class="form-check-input me-2 arr-release-choice" type="checkbox" data-index="' + index +
                '"' + (selected.has(releaseKey(item)) ? ' checked' : '') + (downloading ? ' disabled' : '') + '>' +
                candidateLabel(item) + '</label>' + originalLink(item.release_url) +
                '<small class="d-block text-muted">' + details.filter(Boolean).map(esc).join(' · ') + '</small></div>';
        }).join('');
        body.off('change click').html(warnings +
            '<p class="small text-muted">La cache mostra le corrispondenze del catalogo. File e disponibilità si verificano nella release o nel client.</p>' +
            (candidates || '<p>Nessuna release trovata nella cache.</p>'))
            .on('change', '.arr-release-choice', function () {
                const item = entry.items[Number(this.dataset.index)];
                const key = releaseKey(item);
                if (this.checked) selected.set(key, {title: row.title, item});
                else selected.delete(key);
                updateSelected();
            });
        modal.show();
    }

    tableElement.on('click', '.arr-release-result', async function () {
        const row = table.row($(this).closest('tr')).data();
        let entry = results.get(keyOf(row));
        if (!entry || entry.status === 'cancelled') {
            await search([row]);
            entry = results.get(keyOf(row));
        }
        if (entry?.items) showCandidates(row, entry);
    });

    function renderSummary() {
        const chosen = Array.from(selected.entries());
        const labels = {added: 'Aggiunto', present: 'Già presente', attention: 'Da verificare', error: 'Errore'};
        const entries = chosen.map(([key, {title, item}], index) => {
            const outcome = outcomes.get(key);
            const feedback = Array.isArray(outcome) ? '<ul class="mb-1">' + outcome.map(file =>
                '<li>' + [file.name, labels[file.status], file.message].filter(Boolean).map(esc).join(' · ') + '</li>').join('') + '</ul>' :
                (outcome ? '<div role="status">' + esc(outcome) + '</div>' : '');
            return '<div class="border-bottom py-2"><button class="btn btn-sm btn-outline-secondary float-end arr-release-remove" data-index="' + index +
                '"' + (downloading ? ' disabled' : '') + '>Rimuovi</button><div>' + esc(title) + '</div>' +
                candidateLabel(item) + originalLink(item.release_url) + feedback + '</div>';
        }).join('');
        body.off('change click').html((entries || '<p>Nessuna release selezionata.</p>') +
            '<p class="small text-muted mt-3">Le selezioni scadono quando ricarichi o lasci la pagina. Se chiudi la pagina durante un invio, il server può completare la release in corso.</p>')
            .on('click', '.arr-release-remove', function () {
                selected.delete(chosen[Number(this.dataset.index)][0]);
                renderSummary();
            });
        updateSelected();
    }

    summaryButton.on('click', function () {
        showingSummary = true;
        downloadButton.prop('hidden', false);
        $(modalEl).find('.modal-title').text('Release selezionate');
        renderSummary();
        modal.show();
    });
    downloadButton.on('click', async function () {
        if (downloading || !selected.size) return;
        downloading = true;
        stop();
        renderSummary();
        try {
            for (const [key, {item}] of selected) {
                if (leaving) break;
                const previous = outcomes.get(key);
                if (Array.isArray(previous) && previous.every(file => ['added', 'present'].includes(file.status))) continue;
                outcomes.set(key, 'Invio e verifica…');
                if (showingSummary) renderSummary();
                try {
                    const data = await readJson('/api/arr/releases/download', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({source: item.source, release_id: item.release_id, release_url: item.release_url || ''})
                    });
                    outcomes.set(key, data.files);
                } catch (error) {
                    outcomes.set(key, [{status: 'error', message: error.message}]);
                }
                if (showingSummary) renderSummary();
            }
        } finally {
            downloading = false;
            if (showingSummary) renderSummary();
        }
    });
});
