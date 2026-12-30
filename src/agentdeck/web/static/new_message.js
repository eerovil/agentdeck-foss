// The form for a new message (#6482): opened over the page from the Messages tab or a Work's
// page. The server draws what is in it; here it is only opened, and shut when it is sent.
(function () {
  var kept = '';  // what was typed, while another chat is picked

  function dialog() {
    var box = document.getElementById('new-message');
    if (box) return box;
    box = document.createElement('dialog');
    box.id = 'new-message';
    box.className = 'new-chat new-work new-work-dialog';
    box.setAttribute('aria-label', 'New message');
    box.innerHTML = '<div class="new-work-head"><h2>New message</h2>' +
      '<button type="button" data-new-message-close aria-label="Close New message" title="Close">&times;</button></div>' +
      '<div id="new-message-body"></div>';
    document.body.append(box);
    return box;
  }

  // Closing keeps what was typed, for the same page's next opening.
  function open(work) {
    var box = dialog(), typed = box.querySelector('textarea');
    if (box.dataset.work !== work || !typed || !typed.value.trim()) {
      box.dataset.work = work;
      kept = '';
      box.querySelector('#new-message-body').textContent = 'Reading…';
      htmx.ajax('POST', '/new-message/people', { target: '#new-message-body', swap: 'innerHTML', values: { work: work } });
    }
    if (!box.open) box.showModal();
  }

  function shut() {
    var box = document.getElementById('new-message');
    if (box && box.open) box.close();
  }

  document.addEventListener('click', function (event) {
    if (!event.target.closest) return;
    var opener = event.target.closest('[data-new-message-open]');
    if (opener) open(opener.getAttribute('data-new-message-open'));
    else if (event.target.closest('#new-message .nm-to button')) kept = document.querySelector('#new-message textarea').value;
    else if (event.target.closest('[data-new-message-close]') || event.target.id === 'new-message') shut();
  });
  document.addEventListener('htmx:afterSwap', function () {
    var box = kept && document.querySelector('#new-message textarea');
    if (!box) return;
    box.value = kept;
    kept = '';
  });
  document.addEventListener('new-message-sent', function () {
    shut();
    document.getElementById('new-message-body').textContent = '';
  });
  document.addEventListener('agentdeck:session-navigation', shut);
})();
