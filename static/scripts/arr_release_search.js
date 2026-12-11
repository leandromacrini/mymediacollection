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
    const sourceNames = {mircrew: 'MIRCrew', ddunlimited: 'DDUnlimited', animeworld: 'AnimeWorld'};
    const titleCollator = new Intl.Collator('it', {sensitivity: 'base', numeric: true});
    let releaseOrder = 'relevance';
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
    let candidateItems = [];
    let displayedEntry = null;
    let metadataRun;
    function leaveCandidates() {
        displayedEntry = null;
        metadataRun?.controller.abort();
    }
    modalEl.addEventListener('hide.bs.modal', leaveCandidates);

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
                done: (entry?.items?.length || 0) + ' release' + (entry?.animeworldPending ? ' · AnimeWorld…' : '')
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
    function releaseQuery(row) {
        return new URLSearchParams({
            q: row.title || '', year: row.year || '', tvdbid: row.tvdb_id || '',
            tmdbid: row.tmdb_id || '', imdbid: row.imdb_id || ''
        });
    }

    async function search(rows, onResults) {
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
                const params = releaseQuery(row);
                try {
                    const data = await readJson('/api/arr/releases/search/' + (isTv ? 'tv' : 'movie') + '?' + params,
                        {signal: controller.signal});
                    results.set(key, {status: 'done', items: data.items, errors: data.errors, animeworldPending: true});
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
                if (run.stopped) break;
                const entry = results.get(key);
                onResults?.(entry);
                await searchAnimeWorld(row, entry, run);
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
    window.addEventListener('pagehide', () => { leaving = true; stop(); leaveCandidates(); });
    window.addEventListener('pageshow', event => {
        if (event.persisted) window.location.reload();
        else leaving = false;
    });

    function candidateLabel(item) {
        const source = sourceNames[item.source];
        return '<strong>' + source + '</strong> · ' + esc(item.title_hint || item.clean_title);
    }
    function originalLink(url) {
        return /^https?:\/\//i.test(url || '') ?
            '<a class="btn btn-sm btn-outline-secondary" target="_blank" rel="noopener noreferrer" href="' +
                esc(url) + '">Apri release</a>' : '';
    }
    function updateSelected() {
        summaryButton.text('Selezionate (' + selected.size + ')');
        downloadButton.prop('disabled', downloading || !selected.size);
    }
    function downloadComplete(key) {
        const outcome = outcomes.get(key);
        return Array.isArray(outcome) && outcome.length > 0 &&
            outcome.every(file => ['added', 'present'].includes(file.status));
    }

    function outcomeFeedback(key) {
        const outcome = outcomes.get(key);
        const labels = {added: 'Aggiunto', present: 'Già presente', attention: 'Da verificare', error: 'Errore'};
        if (Array.isArray(outcome)) {
            return '<ul class="mb-1">' + outcome.map(file =>
                '<li>' + [file.name, labels[file.status], file.message].filter(Boolean).map(esc).join(' · ') + '</li>').join('') + '</ul>';
        }
        return esc(outcome);
    }

    function refreshCandidateActions() {
        body.find('.arr-release-download-one').each(function () {
            const item = candidateItems[Number(this.dataset.index)];
            const key = releaseKey(item);
            $(this).prop('disabled', downloading || downloadComplete(key));
            $(this).closest('tr').find('.arr-release-outcome').html(outcomeFeedback(key));
        });
        body.find('.arr-release-choice, .arr-release-season').prop('disabled', downloading);
    }

    async function searchAnimeWorld(row, entry, run) {
        const controller = new AbortController();
        run.controller = controller;
        try {
            const data = await readJson('/api/arr/releases/animeworld/' + (isTv ? 'tv' : 'movie') +
                '?' + releaseQuery(row), {signal: AbortSignal.any([controller.signal, AbortSignal.timeout(20000)])});
            entry.items.push(...data.items);
            if (!data.items.length) entry.animeworldMessage = 'Nessun risultato pertinente su AnimeWorld.';
        } catch (error) {
            entry.animeworldMessage = run.stopped ? 'Ricerca AnimeWorld interrotta.' :
                (error.name === 'TimeoutError' ? 'AnimeWorld non ha risposto in tempo.' : error.message);
        } finally {
            run.controller = null;
            entry.animeworldPending = false;
            if (entry.items.length) entry.status = 'done';
            refreshRows();
            if (displayedEntry === entry && !showingSummary) {
                const scrollTop = body.scrollTop();
                showCandidates(row, entry);
                body.scrollTop(scrollTop);
            }
        }
    }

    const dateFormat = new Intl.DateTimeFormat('it-IT', {dateStyle: 'medium', timeZone: 'Europe/Rome'});

    function formatSize(bytes) {
        if (!bytes) return '';
        const unit = bytes < 1024 ** 3 ? 'MiB' : 'GiB';
        return (bytes / (unit === 'MiB' ? 1024 ** 2 : 1024 ** 3)).toLocaleString('it-IT', {
            maximumFractionDigits: 2
        }) + ' ' + unit;
    }

    function releaseMetadata(item) {
        const value = item.source === 'animeworld' ? item.catalog_added_at : item.created_at;
        const timestamp = Date.parse(item.source === "ddunlimited" ? value?.slice(0, 10) : value);
        const dateLabel = item.source === 'animeworld' ? 'Aggiunta al catalogo' : 'Post';
        const date = Number.isFinite(timestamp) ? dateLabel + ': ' + dateFormat.format(timestamp) :
            (item.source === 'animeworld' ? '' : 'Data del post non disponibile');
        const size = formatSize(item.size_bytes);
        const animeDetails = item.source === 'animeworld' ? [
            item.first_aired ? 'Prima uscita: ' + item.first_aired : item.year,
            item.dubbed && item.language === 'it' ? 'Doppiaggio italiano' : '',
            item.duration_minutes ? item.duration_minutes + ' min' : '',
            item.studio ? 'Studio: ' + item.studio : ''
        ] : [];
        const originalTitle = item.original_title && item.original_title !== item.title_hint ?
            '<small class="d-block text-muted">Titolo originale: ' + esc(item.original_title) + '</small>' : '';
        const sample = item.sample_file ? '<small class="d-block">' +
            esc([item.sample_kind === 'episode' ? 'Primo episodio' : 'File', item.sample_file, formatSize(item.sample_size)]
                .filter(Boolean).join(' · ')) + '</small>' : '';
        const details = [...animeDetails, date, item.quality,
            animeDetails[1] ? '' : item.language?.toUpperCase(), size,
            item.episodes ? 'Episodi: ' + item.episodes : '',
            item.file_count ? 'File: ' + item.file_count : '', item.link_count ? 'Link visibili: ' + item.link_count : '',
            item.links_hidden ? 'Link protetti da «Grazie»' : '', item.source_name || item.category_label];
        return '<small class="d-block text-muted">' + details.filter(Boolean).map(esc).join(' · ') + '</small>' +
            originalTitle + sample +
            (item.technical_info ? '<small class="d-block">' + esc(item.technical_info) + '</small>' : '') +
            (item.magnet_links?.length ? '<details class="small mt-1"><summary>Magnet (' + item.magnet_links.length +
                ')</summary>' + item.magnet_links.map(link => '<input type="text" class="form-control form-control-sm mt-1" ' +
                'aria-label="Link magnet" readonly value="' + esc(link) + '">').join('') + '</details>' : '');
    }

    function canReadMetadata(item) {
        return item.downloadable !== false;
    }

    function metadataMarkup(item, index) {
        const label = item.links_hidden ? 'Sblocca magnet con «Grazie»' : 'Riprova a leggere i dettagli';
        const pending = !item.metadataLoaded && !item.metadataError && canReadMetadata(item);
        const button = item.metadataError || item.links_hidden ?
            '<button type="button" class="btn btn-link btn-sm p-0 arr-release-metadata" data-index="' + index +
            '"' + (item.metadataLoading ? ' disabled' : '') + '>' + label + '</button>' : '';
        return releaseMetadata(item) + button +
            (pending ? '<small class="d-block text-muted">' +
                (item.metadataLoading ? 'Lettura dei dettagli…' : 'Dettagli in attesa') + '</small>' : '') +
            (item.metadataError ? '<small class="d-block text-danger" role="status">' + esc(item.metadataError) + '</small>' : '');
    }

    function refreshItemMetadata(entry, item) {
        if (displayedEntry !== entry) return;
        const index = candidateItems.indexOf(item);
        if (index >= 0) body.find('.arr-release-metadata-cell[data-index="' + index + '"]').html(metadataMarkup(item, index));
    }

    async function loadReleaseMetadata(entry, item, {unlock = false, controller} = {}) {
        if (item.metadataLoading) return;
        item.metadataLoading = true;
        item.metadataError = '';
        refreshItemMetadata(entry, item);
        try {
            const params = new URLSearchParams({release_id: item.release_id, release_url: item.release_url});
            const timeout = AbortSignal.timeout(20000);
            const signal = controller ? AbortSignal.any([controller.signal, timeout]) : timeout;
            const source = item.source === 'ddunlimited' ? 'ddu' : item.source;
            const endpoint = '/api/arr/releases/' + source + '-metadata';
            const data = unlock ? await readJson(endpoint, {
                method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({release_id: item.release_id}), signal
            }) : await readJson(endpoint + '?' + params, {signal});
            Object.assign(item, data, {
                created_at: data.created_at || item.created_at,
                size_bytes: data.size_bytes || item.size_bytes,
                metadataLoaded: true
            });
        } catch (error) {
            if (!controller?.signal.aborted) {
                item.metadataError = error.name === 'TimeoutError' ? 'La lettura ha superato il tempo di attesa.' : error.message;
            }
        } finally {
            item.metadataLoading = false;
            refreshItemMetadata(entry, item);
        }
    }

    async function readPendingMetadata() {
        if (metadataRun || !displayedEntry || downloading) return;
        const run = {entry: displayedEntry, controller: new AbortController()};
        metadataRun = run;
        try {
            while (displayedEntry === run.entry && !run.controller.signal.aborted && !downloading) {
                const item = candidateItems.find(candidate => canReadMetadata(candidate) &&
                    !candidate.metadataLoaded && !candidate.metadataError && !candidate.metadataLoading);
                if (!item) break;
                await loadReleaseMetadata(run.entry, item, {controller: run.controller});
            }
        } finally {
            metadataRun = null;
            if (displayedEntry && (displayedEntry !== run.entry || run.controller.signal.aborted)) readPendingMetadata();
        }
    }

    function showCandidates(row, entry) {
        showingSummary = false;
        if (displayedEntry !== entry) leaveCandidates();
        displayedEntry = entry;
        candidateItems = [];
        downloadButton.prop('hidden', true);
        $(modalEl).find('.modal-title').text(row.year > 0 ? row.title + ' (' + row.year + ')' : row.title);
        const warnings = (entry.errors || []).map(error => '<div class="alert alert-warning">' + esc(error) + '</div>').join('');
        const compareTitles = (a, b) => titleCollator.compare(a.title_hint || a.clean_title, b.title_hint || b.clean_title);
        function renderCandidate(item) {
            const index = candidateItems.push(item) - 1;
            const match = item.match || {};
            const details = ['Pertinenza testuale ' + match.score, ...(match.notes || [])];
            const downloadable = item.downloadable !== false;
            const key = releaseKey(item);
            const chosen = selected.get(key)?.item;
            if (chosen && item.source === 'animeworld') {
                item.season = chosen.season;
                chosen.release_id = item.release_id;
            }
            const season = downloadable && item.source === 'animeworld' && isTv ?
                '<label class="small mt-1">Numera come stagione <input class="form-control form-control-sm d-inline-block w-auto arr-release-season" ' +
                'type="number" min="0" max="99" required data-index="' + index + '" value="' + esc(item.season) + '"></label>' : '';
            return '<tr><td class="text-center">' + (downloadable ? '<input class="form-check-input arr-release-choice" type="checkbox" data-index="' + index +
                '" aria-label="Seleziona ' + esc(item.title_hint || item.clean_title) + '"' +
                (selected.has(key) ? ' checked' : '') + '>' : '') + '</td>' +
                '<td><strong>' + esc(item.title_hint || item.clean_title) + '</strong>' +
                '<div class="arr-release-metadata-cell" data-index="' + index + '">' + metadataMarkup(item, index) + '</div>' +
                '<small class="d-block text-muted">' + details.filter(Boolean).map(esc).join(' · ') + '</small>' + season +
                '<div class="arr-release-outcome small" role="status"></div></td>' +
                '<td class="text-end arr-release-actions"><div class="d-inline-flex gap-1">' +
                originalLink(item.release_url) +
                (downloadable ? '<button type="button" class="btn btn-sm btn-outline-primary arr-release-download-one" data-index="' +
                index + '">Scarica</button>' : '') + '</div></td></tr>';
        }
        const groups = Object.entries(sourceNames).map(([source, label]) => {
            const items = entry.items.filter(item => item.source === source);
            if (!items.length) return '';
            items.sort((a, b) =>
                (releaseOrder === 'relevance' ? (b.match?.score || 0) - (a.match?.score || 0) : 0) ||
                compareTitles(a, b)
            );
            return '<tbody><tr class="table-secondary"><th scope="rowgroup" colspan="3">' +
                label + ' (' + items.length + ')</th></tr>' + items.map(renderCandidate).join('') + '</tbody>';
        }).join('');
        const seasonHint = isTv && candidateItems.some(item => item.source === 'animeworld' && canReadMetadata(item)) ?
            '<p class="small text-muted mb-2">AnimeWorld usa la stagione indicata nei nomi dei file (S01E01, S02E01). Usa 0 per gli speciali.</p>' : '';
        body.off('change click').html(warnings + seasonHint +
            (groups ? '<label class="d-inline-flex align-items-center gap-2 mb-2">Ordina per portale e' +
                '<select class="form-select form-select-sm w-auto arr-release-order">' +
                '<option value="relevance">Pertinenza</option><option value="title">Titolo A–Z</option></select></label>' +
                '<div class="table-responsive"><table class="table table-sm table-striped align-middle mb-0 arr-release-table">' +
                '<thead><tr><th scope="col" class="text-center arr-release-select"><span class="visually-hidden">Selezione</span></th>' +
                '<th scope="col">Release</th><th scope="col" class="text-end arr-release-actions">Azioni</th></tr></thead>' +
                groups + '</table></div>' : '<p>Nessuna release trovata.</p>') +
            '<p class="small text-muted mt-2 mb-0" role="status">' +
            esc(entry.animeworldPending ? 'Ricerca su AnimeWorld…' : entry.animeworldMessage) + '</p>')
            .on('change', '.arr-release-order', function () {
                releaseOrder = this.value;
                showCandidates(row, entry);
                body.find('.arr-release-order').trigger('focus');
            })
            .on('change', '.arr-release-choice', function () {
                const item = candidateItems[Number(this.dataset.index)];
                const key = releaseKey(item);
                const season = this.closest('tr').querySelector('.arr-release-season');
                if (this.checked && season && !season.reportValidity()) {
                    this.checked = false;
                    return;
                }
                if (this.checked) selected.set(key, {title: row.title, item});
                else selected.delete(key);
                updateSelected();
            })
            .on('change', '.arr-release-season', function () {
                const item = candidateItems[Number(this.dataset.index)];
                item.season = Number.isNaN(this.valueAsNumber) ? null : this.valueAsNumber;
                const chosen = selected.get(releaseKey(item));
                if (chosen) chosen.item.season = item.season;
            })
            .on('click', '.arr-release-metadata', function () {
                const item = candidateItems[Number(this.dataset.index)];
                loadReleaseMetadata(entry, item, {unlock: item.source === 'mircrew' && item.links_hidden});
            })
            .on('click', '.arr-release-download-one', function () {
                const season = this.closest('tr').querySelector('.arr-release-season');
                if (season && !season.reportValidity()) return;
                downloadReleases([candidateItems[Number(this.dataset.index)]]);
            });
        body.find('.arr-release-order').val(releaseOrder);
        refreshCandidateActions();
        modal.show();
        readPendingMetadata();
    }

    tableElement.on('click', '.arr-release-result', async function () {
        const row = table.row($(this).closest('tr')).data();
        let entry = results.get(keyOf(row));
        if (!entry || entry.status === 'cancelled') {
            search([row], candidate => {
                if (candidate?.items) showCandidates(row, candidate);
            });
            return;
        }
        if (entry?.items) showCandidates(row, entry);
    });

    function renderSummary() {
        const chosen = Array.from(selected.entries());
        const entries = chosen.map(([key, {title, item}], index) =>
            '<tr><td><div>' + esc(title) + '</div>' + candidateLabel(item) +
            '<div class="small" role="status">' + outcomeFeedback(key) + '</div></td>' +
            '<td class="text-end arr-release-actions"><div class="d-inline-flex gap-1">' +
            originalLink(item.release_url) +
            '<button type="button" class="btn btn-sm btn-outline-danger arr-release-remove" data-index="' + index +
            '"' + (downloading ? ' disabled' : '') + '>Rimuovi</button></div></td></tr>'
        ).join('');
        const summary = entries ? '<div class="table-responsive"><table class="table table-sm table-striped align-middle mb-0 arr-release-table">' +
            '<thead><tr><th scope="col">Release</th><th scope="col" class="text-end arr-release-actions">Azioni</th></tr></thead><tbody>' +
            entries + '</tbody></table></div>' : '<p>Nessuna release selezionata.</p>';
        body.off('change click').html(summary +
            '<p class="small text-muted mt-3">Le selezioni scadono quando ricarichi o lasci la pagina. Se chiudi la pagina durante un invio, il server può completare la release in corso.</p>')
            .on('click', '.arr-release-remove', function () {
                selected.delete(chosen[Number(this.dataset.index)][0]);
                renderSummary();
            });
        updateSelected();
    }

    summaryButton.on('click', function () {
        showingSummary = true;
        leaveCandidates();
        downloadButton.prop('hidden', false);
        $(modalEl).find('.modal-title').text('Release selezionate');
        renderSummary();
        modal.show();
    });
    function refreshDownloadView() {
        if (showingSummary) renderSummary();
        else refreshCandidateActions();
    }

    async function downloadReleases(items) {
        if (downloading || !items.length) return;
        downloading = true;
        metadataRun?.controller.abort();
        stop();
        refreshDownloadView();
        try {
            for (const item of items) {
                if (leaving) break;
                const key = releaseKey(item);
                if (downloadComplete(key)) continue;
                outcomes.set(key, 'Invio e verifica…');
                refreshDownloadView();
                try {
                    const data = await readJson('/api/arr/releases/download', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({source: item.source, release_id: item.release_id,
                            release_url: item.release_url || '', season: item.season, origin: isTv ? 'sonarr' : 'radarr'})
                    });
                    outcomes.set(key, data.files);
                } catch (error) {
                    outcomes.set(key, [{status: 'error', message: error.message}]);
                }
                refreshDownloadView();
            }
        } finally {
            downloading = false;
            refreshDownloadView();
            readPendingMetadata();
        }
    }

    downloadButton.on('click', () => downloadReleases(Array.from(selected.values(), ({item}) => item)));
});
