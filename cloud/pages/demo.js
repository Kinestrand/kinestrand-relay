const note = document.getElementById('preview-note');
note.textContent = 'Proposed prices. This simulation uses sample events and creates no account or charge.';
const receipt = document.createElement('section');
receipt.className = 'card';
receipt.hidden = true;
receipt.setAttribute('role', 'status');
note.before(receipt);
const buttons = document.querySelectorAll('.card button');
buttons.forEach(button => {
  button.textContent = button.id === 'subscribe' ? 'Simulate payment' : 'Simulate 7-day trial';
  button.addEventListener('click', async () => {
    const select = button.closest('.card').querySelector('select');
    const label = select.selectedOptions[0].textContent;
    const interval = period === 'monthly' ? 'month' : 'year';
    const request = {plan: select.value, interval};
    buttons.forEach(item => { item.disabled = true; });
    receipt.hidden = false;
    receipt.textContent = 'Checking subscription and credits…';
    try {
      const response = await fetch('/simulate', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(request)
      });
      if (!response.ok) throw new Error();
      const result = await response.json();
      const title = document.createElement('h2');
      title.textContent = 'Simulation complete · ' + label;
      const details = document.createElement('p');
      details.textContent = 'Simulated payment today ' + result.amount + '. ' +
        (result.banner || 'Subscription active. ') + ' Credits available $' +
        result.credits_available / 1000000 + '. ' +
        (result.can_post ? 'Posting allowed. ' : 'Posting locked. ') +
        (result.duplicate ? 'Duplicate invoice ignored.' : 'Check invoice handling.');
      receipt.replaceChildren(title, details);
    } catch {
      receipt.textContent = 'Simulation failed. Check that the local demo is running and try again.';
    } finally {
      buttons.forEach(item => { item.disabled = false; });
      receipt.scrollIntoView({block: 'nearest'});
    }
  });
});
