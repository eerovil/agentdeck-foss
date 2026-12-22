// A presentation lives outside the Work fragments. Only a deliberate tap can ask the agent.
(function () {
  'use strict';
  function add(parent, tag, text, cls) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (cls) node.className = cls;
    parent.append(node);
    return node;
  }

  function show(button) {
    const work = button.dataset.showChanges;
    const heads = button.dataset.heads;
    const dialog = add(document.body, 'dialog', '', 'work-presentation');
    dialog.setAttribute('aria-label', 'Work changes');
    const bar = add(dialog, 'header');
    add(bar, 'button', '‹ Work').onclick = () => dialog.close();
    const progress = add(bar, 'small', 'Opening…');
    progress.setAttribute('role','status');
    const top = add(bar, 'button', '↑ Overview');
    top.hidden = true;
    const body = add(dialog, 'div');
    const notice = add(body, 'p', 'Checking for saved presentations…');
    const streams = new Map();
    const abort = new AbortController();
    const observer = new MutationObserver(() => {
      const current = document.querySelector('[data-show-changes]');
      if (!current || current.dataset.showChanges !== work || current.dataset.heads !== heads) {
        stop();
        notice.textContent = 'The PR list changed. Reopen to see the latest revisions.';
      }
    });
    function stop() {
      abort.abort();
      observer.disconnect();
      streams.forEach(source => source.close());
      streams.clear();
    }
    observer.observe(button.closest('.work-main'), {childList:true, subtree:true});
    dialog.onclose = () => { stop(); dialog.remove(); };
    document.addEventListener('agentdeck:session-navigation', () => dialog.close(), {signal:abort.signal});
    dialog.showModal();
    fetch('/api/works/' + encodeURIComponent(work) + '/presentation', {
      method:'POST', headers:{'Content-Type':'application/json'}, body:heads, signal:abort.signal
    }).then(async response => {
      const data = await response.json();
      if (abort.signal.aborted) return;
      if (!response.ok) throw new Error(data.detail);
      render(data);
    }).catch(() => {
      if (abort.signal.aborted) return;
      progress.textContent = 'Unavailable';
      notice.textContent = 'Could not open the presentation. Reopen to check saved results.';
    });

    function render({title, items}) {
      notice.textContent = items.length ? '' : 'No pull requests in this Work.';
      add(body, 'small', items.length + (items.length === 1 ? ' pull request' : ' pull requests'), 'eyebrow');
      const heading = add(body, 'h1', title);
      heading.tabIndex = -1;
      const nav = add(body, 'nav');
      nav.setAttribute('aria-label', 'Jump to a pull request');
      top.onclick = () => { dialog.scrollTop = 0; heading.focus({preventScroll:true}); };
      dialog.onscroll = () => { top.hidden = dialog.scrollTop < 220; };
      const pending = new Map();
      let saved = 0;
      function count() { progress.textContent = saved + ' of ' + items.length + ' saved'; }
      for (const item of items) {
        const jump = add(nav, 'button');
        add(jump, 'small', '#' + item.pull.split('#')[1]);
        const label = add(jump, 'span', item.title);
        add(jump, 'span', '↓');
        const section = add(body, 'article');
        section.tabIndex = -1;
        jump.onclick = () => {
          section.scrollIntoView({block:'start'});
          section.focus({preventScroll:true});
        };
        add(section, 'small', item.pull + (item.head ? ' · ' + item.head.slice(0,8) : ''), 'eyebrow');
        const name = add(section, 'h2', item.title);
        const slot = add(section, 'div');
        const code = add(section, 'a', 'View code changes ↗');
        code.href = item.url + '/files';
        code.target = '_blank';
        code.rel = 'noopener';

        function fill({content,status,chat}) {
          slot.replaceChildren();
          if (!content) {
            const waiting = {
              checking:'Checking delivery…',
              scheduled:'Queued for the Work agent.',
              dispatching:'Sending the request to the agent.',
              delivered:'Request delivered. Waiting for the agent to save this section.'
            };
            add(slot, 'p', item.gap || waiting[status] || 'No result saved. Delivery could not be confirmed.');
            if (chat) add(slot, 'a', 'Continue in the original chat ↗').href = chat;
            if (item.batch && !['checking','scheduled','dispatching'].includes(status)) {
              const resume = add(slot, 'details');
              add(resume, 'summary', 'How to resume');
              add(resume, 'small', 'To resume, ask the agent to finish ' + item.batch + '.');
            }
            return;
          }
          name.textContent = label.textContent = content.title;
          if (item.historical) {
            add(slot, 'p', 'Saved at ' + item.historical.slice(0, 12) + '. Current revision unknown.', 'gap');
          }
          add(slot, 'p', content.change);
          const gallery = add(slot, 'div');
          content.shots.forEach((shot, i) => {
            const link = add(gallery, 'a');
            link.dataset.workShot = '';
            link.href = '/api/work-presentations/' + item.section + '/images/' + i;
            const image = add(link, 'img');
            image.width = shot.width;
            image.height = shot.height;
            image.alt = shot.caption;
            image.loading = 'lazy';
            image.src = link.href;
            add(link, 'small', shot.caption);
          });
          if (content.gap) add(slot, 'p', content.gap, 'gap');
          add(slot, 'p', content.example, 'example');
          const details = add(slot, 'details');
          add(details, 'summary', 'What was checked');
          add(details, 'p', content.evidence);
          saved++;
          count();
        }
        if (item.content || item.gap) fill(item);
        else {
          fill({status:'checking'});
          pending.set(item.section,{batch:item.batch,fill});
        }
      }
      count();
      const hint = pending.size && add(body, 'p', 'You can close this view. The agent saves each PR as it finishes.');
      for (const {batch} of pending.values()) {
        if (streams.has(batch)) continue;
        const source = new EventSource('/api/work-presentations/' + batch + '/events');
        streams.set(batch,source);
        source.onerror = () => { if (streams.has(batch)) notice.textContent = 'Updates interrupted. Reconnecting…'; };
        source.onopen = () => { if (streams.has(batch)) notice.textContent = ''; };
        source.onmessage = event => {
          const result = JSON.parse(event.data);
          const row = pending.get(result.section);
          if (!row || row.batch !== batch || abort.signal.aborted) return;
          row.fill(result);
          if (result.content || !['scheduled','dispatching','delivered'].includes(result.status)) {
            pending.delete(result.section);
            if (!pending.size) hint.remove();
            if (![...pending.values()].some(entry => entry.batch === batch)) {
              source.close();
              streams.delete(batch);
            }
          }
        };
      }
    }
  }

  document.addEventListener('click', event => {
    const button = event.target.closest('[data-show-changes]');
    if (button && !document.querySelector('.work-presentation[open]')) show(button);
  });
})();
