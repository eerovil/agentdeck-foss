// The Work page's screenshots, large, one beside the other (#6017).
//
// A tap on a thumbnail (`data-work-shot`) opens its row in a full-window dialog at that
// picture. The pictures sit in a row that scrolls sideways and stops at each one, so a phone's
// own swipe moves between them; the buttons and the arrow keys do the same. A tap on a picture
// drawn smaller than it is shows it at full size, and two fingers zoom any picture: done here,
// as the Android app's web view has no pinch zoom and a browser's would enlarge the buttons too.
// The dialog is the page's own copy of the row,
// outside the swapped section, so a live update never shuts it or moves it.
(function () {
  'use strict';
  if (window.agentdeckWorkShots) return;
  window.agentdeckWorkShots = true;

  var box = null;
  var track, count, caption, original, previous, next;

  function part(tag, className, parent) {
    var el = document.createElement(tag);
    el.className = className;
    parent.appendChild(el);
    return el;
  }
  function button(className, label, text, parent) {
    var el = part('button', className, parent);
    el.type = 'button';
    el.setAttribute('aria-label', label);
    el.textContent = text;
    return el;
  }

  function at() {
    return track.clientWidth ? Math.round(track.scrollLeft / track.clientWidth) : 0;
  }
  function show(index) {
    var last = track.children.length - 1;
    track.scrollLeft = Math.max(0, Math.min(last, index)) * track.clientWidth;
    update();
  }
  function update() {
    var slide = track.children[at()];
    if (!slide) return;
    var total = track.children.length;
    count.textContent = total > 1 ? at() + 1 + ' / ' + total : '';
    caption.textContent = slide.firstChild.alt;
    original.href = slide.firstChild.src;
    previous.hidden = next.hidden = total < 2;
    previous.disabled = at() === 0;
    next.disabled = at() === total - 1;
  }

  function unzoom(slide) {
    slide.classList.remove('zoomed');
    slide.firstChild.style.width = '';
  }

  // Two fingers on a picture: its width follows their distance, and its slide scrolls so that
  // the point between them stays there. One finger then moves it by the browser's own scroll.
  var pinch = null;
  function between(touches) {
    var a = touches[0], b = touches[1];
    return { x: (a.clientX + b.clientX) / 2, y: (a.clientY + b.clientY) / 2,
      apart: Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY) };
  }
  function startPinch(event) {
    pinch = null;
    if (event.touches.length !== 2) return;
    event.preventDefault();
    var slide = track.children[at()];
    var img = slide && slide.firstChild;
    var fingers = between(event.touches);
    if (!img || !img.naturalWidth || !fingers.apart) return;
    var rect = img.getBoundingClientRect();
    // The width it has unzoomed, which pinching back returns to.
    var fit = Math.min(img.naturalWidth, slide.clientWidth,
      slide.clientHeight * img.naturalWidth / img.naturalHeight);
    pinch = { slide: slide, img: img, apart: fingers.apart, width: rect.width, fit: fit,
      most: Math.max(fit * 5, img.naturalWidth * 2),
      x: (fingers.x - rect.left) / rect.width, y: (fingers.y - rect.top) / rect.height };
  }
  function movePinch(event) {
    if (!pinch || event.touches.length !== 2) return;
    event.preventDefault();
    var fingers = between(event.touches);
    var width = Math.min(pinch.most, pinch.width * fingers.apart / pinch.apart);
    if (width <= pinch.fit) { unzoom(pinch.slide); return; }
    pinch.slide.classList.add('zoomed');
    pinch.img.style.width = width + 'px';
    var rect = pinch.img.getBoundingClientRect();
    pinch.slide.scrollLeft += rect.left + pinch.x * rect.width - fingers.x;
    pinch.slide.scrollTop += rect.top + pinch.y * rect.height - fingers.y;
  }

  function build() {
    box = part('dialog', 'shots-dialog', document.body);
    box.setAttribute('aria-label', 'Screenshots');
    var bar = part('div', 'shots-bar', box);
    count = part('span', 'shots-count', bar);
    original = part('a', 'shots-original', bar);
    original.target = '_blank';
    original.rel = 'noopener';
    original.textContent = 'Open original ↗';
    button('shots-close', 'Close', '✕', bar).addEventListener('click', function () { box.close(); });
    track = part('div', 'shots-track', box);
    previous = button('shots-step shots-previous', 'Previous screenshot', '‹', box);
    next = button('shots-step shots-next', 'Next screenshot', '›', box);
    caption = part('p', 'shots-caption', box);

    previous.addEventListener('click', function () { show(at() - 1); });
    next.addEventListener('click', function () { show(at() + 1); });
    track.addEventListener('scroll', update, { passive: true });
    track.addEventListener('click', function (event) {
      var img = event.target;
      if (img.tagName !== 'IMG') { box.close(); return; }
      var slide = img.parentNode;
      if (slide.classList.contains('zoomed')) unzoom(slide);
      else if (img.naturalWidth > img.clientWidth + 1) slide.classList.add('zoomed');
    });
    // On the whole view: a finger that lands on a step button is part of the pinch too.
    box.addEventListener('touchstart', startPinch, { passive: false });
    box.addEventListener('touchmove', movePinch, { passive: false });
    ['touchend', 'touchcancel'].forEach(function (type) {
      box.addEventListener(type, function () { pinch = null; });
    });
    box.addEventListener('close', function () { track.textContent = ''; });
    // On the document: a step button that turns itself off at the last picture loses the focus.
    document.addEventListener('keydown', function (event) {
      if (!box.open || event.altKey || event.ctrlKey || event.metaKey) return;
      var step = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
      if (!step) return;
      event.preventDefault();
      event.stopPropagation();
      show(at() + step);
    }, true);
  }

  document.addEventListener('click', function (event) {
    var link = event.target.closest && event.target.closest('[data-work-shot]');
    // A click meant for a new tab still opens one, and without a dialog the link works as before.
    if (!link || event.button || event.ctrlKey || event.metaKey || event.shiftKey) return;
    if (!window.HTMLDialogElement) return;
    event.preventDefault();
    if (!box) build();
    if (box.open) return;
    var links = Array.prototype.slice.call(link.parentNode.querySelectorAll('[data-work-shot]'));
    track.textContent = '';
    links.forEach(function (each) {
      var img = part('img', '', part('div', 'shots-slide', track));
      img.alt = each.querySelector('img').alt;
      img.loading = 'lazy';
      img.src = each.href;
    });
    box.showModal();
    show(links.indexOf(link));
  });
})();
