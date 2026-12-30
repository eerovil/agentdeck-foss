// The pictures of people's messages (#6532), read when their message comes near the view. They are
// kept only in this page's memory, by message, so that a redraw shows them again at once. A tap
// opens them large (`work_shots.js`). Without them the message's line keeps its link to the service.
(function () {
  'use strict';
  if (window.agentdeckMessagePictures) return;
  window.agentdeckMessagePictures = true;

  var kept = {};  // message id -> {urls, whole}, or a promise of it while it is read
  var last = Promise.resolve();  // one message at a time: the program reads few at once

  function read(place) {
    var id = place.dataset.messagePictures;
    if (!kept[id]) {
      var form = new FormData();
      form.append('place', place.dataset.place);
      form.append('message', id);
      var from = place.dataset.from;
      kept[id] = last = last.then(function () { return fetch(from, {method: 'POST', body: form}); })
        .then(function (got) { if (!got.ok) throw new Error(got.status); return got.formData(); })
        .then(function (files) {
          kept[id] = {whole: files.has('complete'), urls: files.getAll('picture').map(function (one) { return URL.createObjectURL(one); })};
        })
        .catch(function () { delete kept[id]; });  // the next redraw or opening asks again
    }
    if (kept[id].then) kept[id].then(function () { if (place.isConnected && kept[id]) show(place, kept[id]); });
    else show(place, kept[id]);
  }
  function show(place, found) {
    if (place.childElementCount) return;
    found.urls.forEach(function (url) {
      var link = document.createElement('a'), img = document.createElement('img');
      link.href = img.src = url;
      link.target = '_blank';
      link.dataset.workShot = '';
      img.alt = place.dataset.alt;
      link.appendChild(img);
      place.appendChild(link);
    });
    var line = place.nextElementSibling;
    if (line && found.whole && found.urls.length) line.hidden = true;
  }

  var near = new IntersectionObserver(function (entries) {
    entries.forEach(function (entry) {
      if (!entry.isIntersecting) return;
      near.unobserve(entry.target);
      read(entry.target.previousElementSibling);
    });
  }, {rootMargin: '300px'});
  function look() {
    document.querySelectorAll('[data-message-pictures]').forEach(function (place) {
      if (place.dataset.looked) return;
      place.dataset.looked = '1';
      var found = kept[place.dataset.messagePictures];
      if (found && !found.then) show(place, found);
      else near.observe(place.nextElementSibling);  // the line below: this one is empty
    });
  }
  look();
  document.addEventListener('htmx:load', look);
})();
