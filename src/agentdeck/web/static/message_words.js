// Words typed under a conversation outlive the box they were typed in (#6624). A waiting draft may
// go, or another come, while the owner writes: what they typed moves to the box that is there now.
// Nothing is sent by it. After their own press words move only when the press was refused.
(function () {
  'use strict';
  if (window.agentdeckMessageWords) return;
  window.agentdeckMessageWords = true;

  var typed = [], pressed = null;

  function list(e) {  // the deck's own swaps send these events too, some without a target
    return e.detail && e.detail.target && e.detail.target.id === 'work-people-list' ? e.detail.target : null;
  }
  function words(box) {
    var open = box.form.parentElement.querySelector(':scope > input[name=open]');
    return {id: box.id, text: box.value, place: open && open.value, focused: box === document.activeElement, at: box.selectionStart};
  }
  // A redraw may come between a press and its answer: the pressed words wait for the answer.
  document.addEventListener('htmx:beforeRequest', function (e) {
    var box = e.detail.elt.matches('form.wt-draft') && e.detail.elt.querySelector('textarea');
    if (!box || !list(e)) return;
    pressed = words(box);
    pressed.dropped = e.detail.requestConfig.parameters.action === 'dismiss';
  });
  document.addEventListener('htmx:afterRequest', function (e) {
    if (pressed && !e.detail.successful && e.detail.elt.matches('form.wt-draft')) pressed = null;
  });
  document.addEventListener('htmx:beforeSwap', function (e) {
    var people = list(e);
    if (!people) return;
    if (e.detail.requestConfig.verb !== 'get') {
      typed = pressed && !pressed.dropped ? [pressed] : [];
      pressed = null;
      typed.answer = true;
      return;
    }
    typed = Array.from(people.querySelectorAll('.wt-draft textarea')).filter(function (box) {
      return box.value.trim() && box.value !== box.defaultValue && !(pressed && pressed.id === box.id);
    }).map(words);
  });
  document.addEventListener('htmx:afterSwap', function (e) {
    var people = list(e);
    if (!people) return;
    var found = typed;
    typed = [];
    if (found.answer && !people.querySelector(':scope > .bg-bad')) return;
    found.forEach(function (was) {
      if (document.getElementById(was.id)) return;
      var open = Array.from(people.querySelectorAll('input[name=open]')).find(function (one) { return one.value === was.place; });
      var box = open && open.parentElement.querySelector(':scope > .wt-draft textarea');
      if (!box) return;
      box.value = was.text;
      var row = box.closest('details');
      if (row) row.open = true;
      if (was.focused) { box.focus({preventScroll: true}); box.setSelectionRange(was.at, was.at); }
    });
  });
})();
