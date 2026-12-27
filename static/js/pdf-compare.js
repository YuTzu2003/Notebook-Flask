// Shows the old and new PDF side by side and keeps matching pages together.
(function () {
    const root = document.getElementById('pdfComparison');
    if (!root) return;
    pdfjsLib.GlobalWorkerOptions.workerSrc = '/static/vendor/pdfjs/pdf.worker.min.js';

    const GAP = 10;
    const MAX_CANVAS_PIXELS = 16e6;
    const pagePairs = JSON.parse(document.getElementById('pagePairs').textContent);
    const syncToggle = document.getElementById('syncScroll');
    let zoom = 1;
    let leader = null;      // the pane the user is scrolling; the other one follows

    class Pane {
        constructor(side) {
            this.scroller = document.getElementById(side + 'Pdf');
            this.input = document.getElementById(side + 'PdfPage');
            this.pages = [];
            this.wanted = 0;    // position asked for before the PDF was ready

            // Only real user input makes a pane the leader. Otherwise the
            // scroll event caused by following would be sent back again.
            ['wheel', 'pointerdown', 'touchstart', 'keydown'].forEach(type =>
                this.scroller.addEventListener(type, () => { leader = this; }, {passive: true}));
            this.scroller.addEventListener('scroll', () => {
                this.showPageNumber();
                if (leader === this) follow();
            });
            this.input.addEventListener('change', () => {
                const page = Number.parseInt(this.input.value, 10);
                if (!this.pages.length || !Number.isInteger(page)) return this.showPageNumber();
                leader = this;
                this.moveTo(Math.min(Math.max(page, 1), this.pages.length) - 1);
                follow();
            });
        }

        async load() {
            const pdf = await pdfjsLib.getDocument(this.scroller.dataset.pdfUrl).promise;
            const pages = await Promise.all(Array.from({length: pdf.numPages}, (_, i) => pdf.getPage(i + 1)));
            this.scroller.textContent = '';
            this.pages = pages.map(page => {
                const element = document.createElement('div');
                element.className = 'pdf-page';
                this.scroller.appendChild(element);
                return {page, element, size: page.getViewport({scale: 1}), top: 0, height: 0};
            });
            // Draw pages shortly before they are visible and free them again,
            // so a manual of several hundred pages does not fill the memory.
            this.observer = new IntersectionObserver(entries => entries.forEach(entry => {
                const item = this.pages[Number(entry.target.dataset.index)];
                if (entry.isIntersecting) this.draw(item); else this.clear(item);
            }), {root: this.scroller, rootMargin: '600px 0px'});
            this.pages.forEach((item, index) => { item.element.dataset.index = index; });
            this.layout(this.wanted);
        }

        layout(position = this.position()) {
            if (!this.pages.length) return;
            this.observer.disconnect();
            const width = (this.scroller.clientWidth - 2 * GAP) * zoom;
            let top = GAP;
            this.pages.forEach(item => {
                this.clear(item);
                item.scale = width / item.size.width;
                item.top = top;
                item.height = item.size.height * item.scale;
                item.element.style.width = width + 'px';
                item.element.style.height = item.height + 'px';
                top += item.height + GAP;
            });
            this.moveTo(position);
            this.pages.forEach(item => this.observer.observe(item.element));
        }

        async draw(item) {
            if (item.task) return;
            const viewport = item.page.getViewport({scale: item.scale});
            const ratio = Math.min(window.devicePixelRatio || 1,
                Math.sqrt(MAX_CANVAS_PIXELS / (viewport.width * viewport.height)));
            const canvas = document.createElement('canvas');
            canvas.width = Math.floor(viewport.width * ratio);
            canvas.height = Math.floor(viewport.height * ratio);
            const task = item.task = item.page.render({
                canvasContext: canvas.getContext('2d'), viewport,
                transform: [ratio, 0, 0, ratio, 0, 0],
            });
            item.element.replaceChildren(canvas);
            try {
                await task.promise;
                // Invisible text over the picture, so it can be selected.
                const textContent = await item.page.getTextContent();
                if (item.task !== task) return;
                const layer = document.createElement('div');
                layer.className = 'pdf-text';
                layer.style.setProperty('--scale-factor', item.scale);
                item.element.appendChild(layer);
                pdfjsLib.renderTextLayer({textContentSource: textContent, container: layer, viewport, textDivs: []});
            } catch (error) {
                if (error?.name !== 'RenderingCancelledException') console.error(error);
            }
        }

        clear(item) {
            if (!item.task) return;
            item.task.cancel();
            item.task = null;
            item.element.replaceChildren();
            item.page.cleanup();
        }

        // A position is the page index plus how far down that page we are.
        position() {
            if (!this.pages.length) return this.wanted;
            const y = this.scroller.scrollTop + GAP;
            let low = 0, high = this.pages.length - 1;
            while (low < high) {
                const middle = Math.ceil((low + high) / 2);
                if (this.pages[middle].top <= y) low = middle; else high = middle - 1;
            }
            const item = this.pages[low];
            return low + Math.min(Math.max((y - item.top) / (item.height + GAP), 0), .9999);
        }

        moveTo(position) {
            this.wanted = position;
            if (!this.pages.length) return;
            const index = Math.min(Math.max(Math.floor(position), 0), this.pages.length - 1);
            const item = this.pages[index];
            this.scroller.scrollTop = item.top - GAP + Math.min(position - index, 1) * (item.height + GAP);
            this.showPageNumber();
        }

        showPageNumber() {
            if (!this.pages.length || document.activeElement === this.input && leader !== this) return;
            // The page that fills the middle of the view is the one being read.
            const middle = this.scroller.scrollTop + this.scroller.clientHeight / 2;
            let index = this.pages.findIndex(item => item.top + item.height + GAP > middle);
            if (index < 0) index = this.pages.length - 1;
            this.input.value = index + 1;
        }
    }

    const oldPane = new Pane('old'), newPane = new Pane('new');

    // Matching pages move together. Pages that exist on one side only move
    // past while the other side waits (or moves through its own extra pages).
    function translate(position, from, to) {
        const knots = [[0, 0]];
        pagePairs.forEach(pair => {
            knots.push([pair[from] - 1, pair[to] - 1], [pair[from], pair[to]]);
        });
        const panes = [oldPane, newPane];
        knots.push([panes[from].pages.length, panes[to].pages.length]);
        let index = 1;
        while (index < knots.length - 1 && knots[index][0] <= position) index += 1;
        const [a, b] = knots[index - 1], [c, d] = knots[index];
        return c > a ? b + (d - b) * Math.min((position - a) / (c - a), 1) : d;
    }

    function follow() {
        if (!syncToggle.checked || !leader || !oldPane.pages.length || !newPane.pages.length) return;
        const [other, from, to] = leader === oldPane ? [newPane, 0, 1] : [oldPane, 1, 0];
        other.moveTo(translate(leader.position(), from, to));
        other.scroller.scrollLeft = leader.scroller.scrollLeft;
    }

    syncToggle.addEventListener('change', () => { leader = leader || oldPane; follow(); });

    function setZoom(value) {
        zoom = Math.min(Math.max(value, .5), 3);
        document.getElementById('zoomLevel').textContent = Math.round(zoom * 100) + '%';
        oldPane.layout();
        newPane.layout();
    }
    document.getElementById('zoomOut').addEventListener('click', () => setZoom(zoom - .25));
    document.getElementById('zoomIn').addEventListener('click', () => setZoom(zoom + .25));

    let resizeTimer, lastWidth = window.innerWidth;
    window.addEventListener('resize', () => {
        if (window.innerWidth === lastWidth) return;
        lastWidth = window.innerWidth;
        clearTimeout(resizeTimer);
        resizeTimer = setTimeout(() => { oldPane.layout(); newPane.layout(); }, 200);
    });

    window.pdfCompare = {
        goTo(oldPage, newPage) {
            leader = null;
            oldPane.moveTo(oldPage - 1);
            newPane.moveTo(newPage - 1);
        },
    };

    [oldPane, newPane].forEach(pane => pane.load().catch(error => {
        console.error(error);
        pane.scroller.innerHTML = '<div class="pdf-message">PDF 載入失敗，請重新整理頁面。</div>';
    }));
})();
