import { get, set, element, on } from './demo-common.mjs';
const key = 'opsledger-browser-demo-v1';
const opening = 28;
const fresh = () => ({ state: 'Draft', log: [], request: null, receipt: null });
function restore() {
  try {
    const value = JSON.parse(localStorage.getItem(key));
    const allowed = ['Draft', 'Submitted', 'Approved', 'Rejected', 'Outcome unknown', 'Acknowledged'];
    if (allowed.includes(value?.state) && Array.isArray(value.log) && value.log.length <= 5 &&
        (value.state === 'Draft' || Number.isInteger(value.request?.quantity))) return value;
  } catch {}
  return fresh();
}
let current = restore();

function render() {
  const owner = get('role').value === 'owner';
  set('stock', current.receipt ? opening + current.request.quantity : opening);
  set('effects', current.receipt ? '1' : '0');
  set('state', current.state);
  set('request-summary', current.request
    ? current.request.id + ' · ' + current.request.quantity + ' units · ' + current.request.reason
    : 'Survey sensor kit · SKU KIT-101');
  get('submit').disabled = owner || current.state !== 'Draft';
  get('approve').disabled = !owner || current.state !== 'Submitted';
  get('reject').disabled = !owner || current.state !== 'Submitted';
  get('timeout').disabled = !owner || current.state !== 'Approved';
  get('retry').disabled = !owner || current.state !== 'Outcome unknown';
  get('empty').hidden = current.log.length > 0;
  get('log').replaceChildren(...current.log.map(({ title, note }) => {
    const item = element('li');
    item.append(element('strong', title), element('span', note));
    return item;
  }));
}
function save(state, title, note) {
  current.state = state;
  current.log.push({ title, note });
  try { localStorage.setItem(key, JSON.stringify(current)); } catch {}
  set('notice', note);
  render();
}
on('role', render, 'change');
on('request-form', event => {
  event.preventDefault();
  const quantity = get('quantity').valueAsNumber;
  const reason = get('reason').value.trim();
  if (get('role').value !== 'editor' || current.state !== 'Draft') return;
  if (!Number.isInteger(quantity) || !quantity || opening + quantity < 0 || quantity > 100 || !reason) {
    set('notice', 'Enter a nonzero whole quantity within the available stock and a reason.'); return;
  }
  current.request = { id: 'ADJ-' + crypto.randomUUID().slice(0, 8), quantity, reason };
  save('Submitted', 'Editor submitted adjustment', 'The owner can now review the submitted quantity and reason.');
}, 'submit');
on('approve', () => save('Approved', 'Separate owner approved', 'The approved adjustment is ready for the simulated receiver.'));
on('reject', () => save('Rejected', 'Owner rejected adjustment', 'The inventory balance is unchanged.'));
on('timeout', () => {
  current.receipt = current.request.id + '-receipt';
  save('Outcome unknown', 'Receiver committed · acknowledgment lost',
    'The receiver applied the change. The sender still needs the stored receipt.');
});
on('retry', () => save('Acknowledged', 'Stored receipt recovered', 'Retry reused ' + current.receipt + '. Stock changed once.'));
on('reset', () => {
  current = fresh();
  try { localStorage.removeItem(key); } catch {}
  get('role').value = 'editor';
  get('request-form').reset();
  set('notice', 'Demo reset to 28 units.');
  render();
});
render();
