const statusEl = document.getElementById('status');
const money = cents => new Intl.NumberFormat('en', {style:'currency', currency:'NGN'}).format((cents || 0) / 100);
async function api(path, options = {}) {
  const response = await fetch(path, {headers:{'Content-Type':'application/json'}, credentials:'same-origin', ...options});
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || 'Request failed');
  return data;
}
function setText(id, value) { document.getElementById(id).textContent = value; }
async function loadWorkspace() {
  try {
    const me = await api('/api/me');
    document.getElementById('sessionBox').textContent = me.org.name + ' · ' + me.user.role;
    const [dash, stock, sales] = await Promise.all([api('/api/dashboard'), api('/api/stock'), api('/api/sales_orders?limit=10')]);
    statusEl.textContent = 'Live data for ' + me.org.name + '. Currency ' + me.org.currency + '.';
    if (window.StockVaultPlatform) { window.StockVaultPlatform.mount('#platformWorkspace').catch(() => {}); }
    document.getElementById('kpis').innerHTML = [
      ['Stock value', money(dash.stock_value_cents)], ['Units on hand', dash.total_units],
      ['Revenue', money(dash.sales.revenue)], ['Outstanding', money(dash.outstanding_cents)]
    ].map(([label, value]) => '<div class="kpi"><small>' + label + '</small><strong>' + value + '</strong></div>').join('');
    document.getElementById('stockBody').innerHTML = stock.items.map(item =>
      '<tr><td><strong>' + escapeHtml(item.name) + '</strong><br><small>' + escapeHtml(item.sku) + '</small></td><td>' + item.on_hand + '</td><td>' + item.reserved + '</td><td>' + item.available + '</td><td>' + money(item.value_cents) + '</td></tr>').join('') || '<tr><td colspan="5">No products yet.</td></tr>';
    const alerts = [];
    dash.low_stock.forEach(item => alerts.push('Low stock: ' + item.name + ' has ' + item.available + ' available.'));
    dash.expiring_soon.forEach(batch => alerts.push('Expiry soon: ' + batch.product_name + ' lot ' + batch.lot + ' expires ' + batch.expiry_date + '.'));
    document.getElementById('alerts').innerHTML = (alerts.length ? alerts : ['No low stock or expiry alerts.']).map(x => '<li>' + escapeHtml(x) + '</li>').join('');
    document.getElementById('salesBody').innerHTML = sales.items.map(order =>
      '<tr><td>#' + order.id + '<br><small>' + escapeHtml(order.customer_name || 'Walk in') + '</small></td><td>' + escapeHtml(order.status) + '</td><td>' + money(order.total_cents) + '</td><td>' + money(order.paid_cents) + '</td></tr>').join('') || '<tr><td colspan="4">No sales orders yet.</td></tr>';
  } catch (error) {
    statusEl.textContent = error.message + '. Open the demo or sign in.';
  }
}
function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
}
document.getElementById('demoBtn').addEventListener('click', async () => {
  statusEl.textContent = 'Opening demo workspace...';
  try { await api('/api/demo', {method:'POST', body:'{}'}); await loadWorkspace(); document.getElementById('workspace').scrollIntoView({behavior:'smooth'}); }
  catch (error) { statusEl.textContent = error.message; }
});
document.getElementById('refreshBtn').addEventListener('click', loadWorkspace);
document.getElementById('registerForm').addEventListener('submit', async event => {
  event.preventDefault();
  const body = Object.fromEntries(new FormData(event.target).entries());
  try { await api('/api/register', {method:'POST', body:JSON.stringify(body)}); await loadWorkspace(); }
  catch (error) { statusEl.textContent = error.message; }
});
document.getElementById('loginForm').addEventListener('submit', async event => {
  event.preventDefault();
  const body = Object.fromEntries(new FormData(event.target).entries());
  try { await api('/api/login', {method:'POST', body:JSON.stringify(body)}); await loadWorkspace(); }
  catch (error) { statusEl.textContent = error.message; }
});
loadWorkspace();
