// Keeps what the person picked and typed in a chat's open questions (#3451), on a Work page
// or an opened Inbox row of a deck whose core is off. The chat page has its own (`chat/`).
//
// The question box is redrawn whenever a question is added, answered or dismissed, and a
// redraw would otherwise wipe the answers half given to the questions still open. Each
// change is saved per chat in sessionStorage and put back whenever the box is drawn again.
// A secret answer is never saved.
(function () {
  'use strict';

  var PREFIX = 'agentdeck:question-draft:';
  var FIELD = /^(answer|other)__/;

  function storageKey(form) { return PREFIX + form.dataset.questionDrafts; }

  function read(form) {
    try {
      return JSON.parse(sessionStorage.getItem(storageKey(form)) || '{}') || {};
    } catch (_) { return {}; }
  }

  function write(form, saved) {
    try {
      if (Object.keys(saved).length) {
        sessionStorage.setItem(storageKey(form), JSON.stringify(saved));
      } else sessionStorage.removeItem(storageKey(form));
    } catch (_) {}
  }

  // A secret question's controls, its choices too (#5341 review), are never kept.
  function hidden(el) { return el.type === 'password' || Boolean(el.closest('[data-secret]')); }

  function fields(form) {
    return Array.from(form.elements).filter(function (el) {
      return el.name && FIELD.test(el.name) && !hidden(el);
    });
  }

  // A secret is never kept (#4610), and one an older page saved is never put back.
  function isSecret(value) { return /^\s*\/secret(?:\s|$)/.test(value); }

  function save(form) {
    var saved = {};
    fields(form).forEach(function (el) {
      if (el.type === 'radio' || el.type === 'checkbox') {
        if (!el.checked) return;
        (saved[el.name] = saved[el.name] || []).push(el.value);
      } else if (el.value && !isSecret(el.value)) saved[el.name] = el.value;
    });
    write(form, saved);
  }

  function restore(form) {
    var saved = read(form);
    var names = Object.keys(saved);
    var secretNames = {};
    Array.from(form.elements).forEach(function (el) {
      if (el.name && hidden(el)) secretNames[el.name] = true;
    });
    names.filter(function (name) {
      return secretNames[name] || (typeof saved[name] === 'string' && isSecret(saved[name]));
    }).forEach(function (name) { delete saved[name]; });
    if (Object.keys(saved).length < names.length) write(form, saved);
    fields(form).forEach(function (el) {
      if (!(el.name in saved)) return;
      var value = saved[el.name];
      if (el.type === 'radio' || el.type === 'checkbox') {
        if (Array.isArray(value) && value.indexOf(el.value) !== -1) el.checked = true;
      } else if (!el.value && typeof value === 'string') el.value = value;
    });
  }

  function restoreWithin(root) {
    if (!root || !root.querySelectorAll) return;
    var forms = root.matches && root.matches('form[data-question-drafts]')
      ? [root] : Array.from(root.querySelectorAll('form[data-question-drafts]'));
    forms.forEach(restore);
  }

  function draftForm(target) {
    return target && target.closest ? target.closest('form[data-question-drafts]') : null;
  }

  document.addEventListener('input', function (event) {
    var form = draftForm(event.target);
    if (form) save(form);
  });
  document.addEventListener('change', function (event) {
    var form = draftForm(event.target);
    if (form) save(form);
  });
  // Enter in a text field presses the form's first submit button, which in an open-questions
  // box is the first question's Dismiss: the answer typed was thrown away (#3749). It sends
  // the answer instead by clicking Submit answer: the form's own checks still run, and htmx
  // takes the decision from the button last clicked, not from requestSubmit's submitter.
  // htmx wires a box the live update just swapped in only when the swap settles, a few
  // milliseconds later; a click before that was a plain browser submit, a GET that put the
  // typed answer in the page address (#4192). htmx.process wires it now, and does nothing
  // to a form it already wired.
  document.addEventListener('keydown', function (event) {
    if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return;
    var input = event.target;
    if (!input.matches || !input.matches('input.interaction-other')) return;
    var form = input.form;
    if (!form || !form.matches('form[data-agentdeck-action="interaction"]')) return;
    var submit = form.querySelector('button[name="decision"][value="accept"]');
    if (!submit) return;
    event.preventDefault();
    if (window.htmx) window.htmx.process(form);
    submit.click();
  });
  // Any redraw of the box. Only empty fields are filled, so a repeat is harmless.
  document.addEventListener('htmx:load', function (event) { restoreWithin(event.target); });
  document.addEventListener('htmx:afterSwap', function (event) { restoreWithin(event.target); });
  // A submit that went through: what it answered or dismissed is gone for good, so only
  // the questions the answer leaves in the box keep their saved answers.
  // An answer that replaced its whole box took the form out of the page, and htmx then
  // tells the nearest part still in it, not the form (#5341): the request's form is kept here.
  var sending = new WeakMap();
  document.addEventListener('htmx:beforeRequest', function (event) {
    var form = draftForm(event.detail && event.detail.elt);
    if (!form) return;
    form._draftWrap = form.closest('[data-fr-box]');
    if (event.detail.xhr) sending.set(event.detail.xhr, form);
  });
  document.addEventListener('htmx:afterRequest', function (event) {
    var xhr = event.detail && event.detail.xhr;
    var form = draftForm(event.detail && event.detail.elt) || (xhr && sending.get(xhr));
    if (!form || !event.detail.successful) return;
    var saved = read(form);
    var key = storageKey(form);
    // The box the answer left, in a wrapper that outlives the swap (#5341).
    var wrap = form._draftWrap;
    var box = wrap && wrap.querySelector('.pending-interaction');
    var open = {};
    if (box) {
      box.querySelectorAll('[name]').forEach(function (el) { open[el.name] = true; });
    }
    Object.keys(saved).forEach(function (name) { if (!open[name]) delete saved[name]; });
    try {
      if (Object.keys(saved).length) sessionStorage.setItem(key, JSON.stringify(saved));
      else sessionStorage.removeItem(key);
    } catch (_) {}
  });
  // An opened front-page row draws its box from a fetch, which fires no htmx:load: it puts
  // the answers back itself, before it decides whether Send is on (#5341).
  window.AgentDeckQuestionDrafts = {restoreWithin: restoreWithin};
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () { restoreWithin(document); });
  } else restoreWithin(document);
})();
