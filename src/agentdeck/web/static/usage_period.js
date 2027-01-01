// The Usage page's period (#6996): drag over the week's chart, press a day, or type both ends.
(() => {
  const form = document.querySelector('.up-when');
  if (!form) return;
  // The start of each hour of the chart, and the last one's end, in the deck's own time.
  const times = form.dataset.times.trim().split(/\s+/), hours = times.length - 1;
  const midnights = times.flatMap((time, hour) => (time.endsWith('T00:00') ? [hour] : []));
  const fields = [form.elements.from, form.elements.to];
  const figures = document.querySelector('.up-figures');
  // Dimmed until the new ones are in, so a failed request never passes for the period shown.
  let wanted = '';
  figures.addEventListener('htmx:afterSwap', (event) => {
    if (event.detail.requestConfig.path === wanted) figures.classList.remove('up-old');
  });
  const said = form.querySelector('.up-said');
  const clamp = (value, low, high) => Math.min(high, Math.max(low, value));
  // Both ends in hours from the chart's left edge.
  let range;
  const typed = () => {
    // Whole hours: the start goes down to one and the end up, as on the server.
    const from = clamp(times.findLastIndex((time) => time <= fields[0].value), 0, hours - 1);
    const to = times.findIndex((time) => time >= fields[1].value);
    range = [from, Math.max(to < 0 ? hours : to, from + 1)];
  };
  const words = (hour) => {
    const day = new Date(times[hour]).toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short' });
    return `${day} ${times[hour].slice(11)}`;
  };
  const dayOf = (hour) => [midnights.findLast((m) => m <= hour) ?? 0, midnights.find((m) => m > hour) ?? hours];

  function load() {
    fields.forEach((field, i) => { field.value = times[range[i]]; });
    const query = new URLSearchParams(new FormData(form));
    history.replaceState(history.state, '', `/usage?${query}`);
    document.querySelectorAll('.up nav [aria-current]').forEach((a) => a.removeAttribute('aria-current'));
    figures.classList.add('up-old');
    wanted = `/partials/usage?${query}`;
    htmx.ajax('GET', wanted, { target: figures, swap: 'innerHTML' });
  }

  // One chart to pick on, showing the hours of ``view``; ``picked`` runs after each pick.
  function brush(box, view, picked = () => {}) {
    const pick = document.createElement('div');
    pick.className = 'up-pick';
    pick.innerHTML = '<i></i><i></i><b role="slider" tabindex="0" aria-label="From"></b><b role="slider" tabindex="0" aria-label="To"></b>';
    const [before, after, ...grips] = pick.children;
    const svg = box.querySelector('svg');
    svg.replaceWith(pick);
    pick.prepend(svg);
    const place = (hour) => clamp((hour - view[0]) / (view[1] - view[0]) * 100, 0, 100);
    const draw = () => {
      before.style.width = `${place(range[0])}%`;
      after.style.width = `${100 - place(range[1])}%`;
      grips.forEach((grip, i) => {
        grip.style.left = `${place(range[i])}%`;
        grip.setAttribute('aria-valuemin', 0);
        grip.setAttribute('aria-valuemax', hours);
        grip.setAttribute('aria-valuenow', range[i]);
        grip.setAttribute('aria-valuetext', words(range[i]));
      });
    };
    const hourAt = (x) => {
      const { left, width } = pick.getBoundingClientRect();
      return clamp(view[0] + (x - left) / width * (view[1] - view[0]), view[0], view[1]);
    };
    let drag = null;
    pick.addEventListener('pointerdown', (event) => {
      if (event.button) return;
      const { left, width } = pick.getBoundingClientRect();
      const far = range.map((h) => Math.abs(event.clientX - left - place(h) / 100 * width));
      const end = far[0] < far[1] ? 0 : 1;
      // An edge is taken by its grip, 14 px to each side; elsewhere a new period starts.
      drag = { x: event.clientX, was: range, other: far[end] < 14 ? range[1 - end] : null, moved: false };
      pick.setPointerCapture(event.pointerId);
    });
    pick.addEventListener('pointermove', (event) => {
      if (!drag || (!drag.moved && Math.abs(event.clientX - drag.x) < 6)) return;
      drag.moved = true;
      const from = drag.other ?? hourAt(drag.x), to = hourAt(event.clientX);
      const low = Math.round(Math.min(from, to));
      range = [Math.min(low, hours - 1), Math.max(low + 1, Math.round(Math.max(from, to)))];
      show();
    });
    pick.addEventListener('pointerup', (event) => {
      if (!drag) return;
      const { moved } = drag;
      drag = null;
      if (!moved) {
        const hour = Math.min(Math.floor(hourAt(event.clientX)), view[1] - 1);
        range = view[1] - view[0] > 48 ? dayOf(hour) : [hour, hour + 1];
      }
      picked();
      show();
      load();
    });
    // The browser took the finger for scrolling the page.
    pick.addEventListener('pointercancel', () => { if (drag) range = drag.was; drag = null; show(); });
    grips.forEach((grip, i) => grip.addEventListener('keydown', (event) => {
      const step = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
      if (!step) return;
      event.preventDefault();
      range = range.slice();
      range[i] = i ? clamp(range[1] + step, range[0] + 1, view[1]) : clamp(range[0] + step, view[0], range[1] - 1);
      picked();
      show();
      clearTimeout(brush.wait);
      brush.wait = setTimeout(load, 500);
    }));
    return draw;
  }

  const zoom = form.querySelector('.up-zoom');
  let drawZoom = () => {};
  const week = form.querySelector('.usage-chart');
  function enlarge() {
    const view = [dayOf(range[0])[0], dayOf(range[1] - 1)[1]];
    const long = view[1] - view[0];
    zoom.hidden = long > 72; // more than three days is no closer than the week
    if (zoom.hidden) return;
    const svg = week.querySelector('svg').cloneNode(true);
    svg.setAttribute('viewBox', `${view[0] * 4} -4 ${long * 4} 108`);
    const step = long > 24 ? 12 : 6;
    const marks = times.slice(...view).map((time, i) => {
      const clock = time.slice(11, 13);
      return clock % step ? '' : `<span style="left: ${i / long * 100}%">${clock}</span>`;
    });
    zoom.innerHTML = `<div class="week-chart"><div class="week-chart-days" aria-hidden="true">${marks.join('')}</div></div>`;
    zoom.firstChild.prepend(svg);
    drawZoom = brush(zoom, view);
  }
  const drawWeek = brush(week, [0, hours], enlarge);
  function show() {
    drawWeek();
    drawZoom();
    const long = range[1] - range[0];
    said.textContent = `${words(range[0])} – ${words(range[1])}, ${long < 48 ? `${long} h` : `${Math.round(long / 24 * 10) / 10} days`}`;
  }
  fields.forEach((field) => field.addEventListener('change', () => {
    if (fields.some((f) => !f.value)) return;
    typed();
    enlarge();
    show();
    load();
  }));
  typed();
  enlarge();
  show();
})();
