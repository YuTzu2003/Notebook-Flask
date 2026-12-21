(function () {
    const cards = Array.from(document.querySelectorAll('.change-card'));
    let activeKind = 'all';
    let crossPageOnly = false;
    let currentIndex = -1;

    let navigationSequence = 0;
    function showPdf(card) {
        const button = card.querySelector('.show-pdf');
        if (!button) return;
        navigationSequence += 1;
        [['oldPdf', button.dataset.oldPage], ['newPdf', button.dataset.newPage]].forEach(([id, page]) => {
            const frame = document.getElementById(id);
            if (!frame) return;
            const number = Number.parseInt(page, 10);
            if (!Number.isInteger(number) || number < 1) return;
            // A fragment-only iframe navigation is ignored by some built-in
            // PDF viewers. Change the URL as well to reload at the target page.
            const url = new URL(frame.dataset.pdfUrl, window.location.href);
            url.searchParams.set('view_page', number);
            url.searchParams.set('navigation', navigationSequence);
            url.hash = 'page=' + number;
            frame.src = url.toString();
            const label = document.getElementById(id + 'Page');
            if (label) label.textContent = '目標頁：' + number;
        });
        document.getElementById('pdfComparison')?.scrollIntoView({behavior: 'smooth', block: 'start'});
    }
    document.querySelectorAll('.show-pdf').forEach(button => button.addEventListener('click', () => showPdf(button.closest('.change-card'))));

    function visibleCards() {
        return cards.filter(card => !card.classList.contains('is-hidden'));
    }

    function applyFilter() {
        cards.forEach(card => {
            const kindMatches = activeKind === 'all' || card.dataset.kind === activeKind;
            const crossMatches = !crossPageOnly || card.dataset.crossPage === 'true';
            card.classList.toggle('is-hidden', !(kindMatches && crossMatches));
        });
        currentIndex = -1;
        cards.forEach(card => card.classList.remove('is-current'));
    }

    function move(step) {
        const visible = visibleCards();
        if (!visible.length) return;
        currentIndex = (currentIndex + step + visible.length) % visible.length;
        visible.forEach(card => card.classList.remove('is-current'));
        const card = visible[currentIndex];
        card.classList.add('is-current');
        card.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }

    document.querySelectorAll('#changeFilters button').forEach(button => {
        button.addEventListener('click', () => {
            const kind = button.dataset.kind;
            const cross = button.dataset.crossPage === 'true';
            if (kind) {
                activeKind = kind;
                crossPageOnly = false;
            } else if (cross) {
                crossPageOnly = !crossPageOnly;
                if (!crossPageOnly) activeKind = 'all';
            }
            document.querySelectorAll('#changeFilters button').forEach(item => {
                item.classList.toggle('active', item === button);
                item.classList.toggle('btn-primary', item === button);
                item.classList.toggle('btn-outline-secondary', item !== button);
            });
            applyFilter();
        });
    });

    document.getElementById('previousChange')?.addEventListener('click', () => move(-1));
    document.getElementById('nextChange')?.addEventListener('click', () => move(1));
})();
