const $ = id => document.getElementById(id);
const gb = bytes => bytes >= 1e9 ? `${(bytes / 1e9).toFixed(2)}GB` : `${(bytes / 1e6).toFixed(1)}MB`;

export function initPhone({ request, getPlaylists, read, write }) {
  const dialog = $('phone-dialog');
  let devices = [], timer = 0, running = false, busy = false;
  const post = (action, body = {}) => request(`/api/phone/${action}`, { method: 'POST', body: JSON.stringify(body) });
  const show = (message, error = false) => { $('phone-message').textContent = message; $('phone-message').classList.toggle('error', error); };
  const device = () => devices.find(item => item.serial === $('phone-device').value);
  const checkedIds = () => [...$('phone-playlists').querySelectorAll('input:checked')].map(input => input.value);
  const options = () => ({ serial: $('phone-device').value, storage: $('phone-storage').value, folder: $('phone-folder').value.trim(), playlistIds: checkedIds() });

  function updateButtons() {
    const ready = !running && !busy && device()?.state === 'device';
    $('phone-plan').disabled = $('phone-start').disabled = !ready || !$('phone-storage').value || !checkedIds().length;
    $('phone-wifi').disabled = !ready; $('phone-wifi').textContent = device()?.wifi ? 'WiFi接続を終了' : 'WiFi接続を有効化';
    $('phone-refresh').disabled = running || busy; $('phone-cancel').disabled = !running;
  }
  function fillStorages(preferred = read('ndpl:phoneStorage', '')) {
    const storages = device()?.storages || [];
    $('phone-storage').replaceChildren(...storages.map(item => new Option(`${item.label}（空き ${gb(item.free)}）`, item.path)));
    if (storages.some(item => item.path === preferred)) $('phone-storage').value = preferred;
    updateButtons();
  }
  async function refresh(preferred = $('phone-device').value) {
    devices = await request('/api/phone/devices');
    $('phone-device').replaceChildren(...devices.map(item => new Option(`${item.model}（${item.wifi ? 'WiFi' : 'USB'}）${item.state === 'device' ? '' : ` - ${item.state}`}`, item.serial)));
    if (devices.some(item => item.serial === preferred)) $('phone-device').value = preferred;
    fillStorages($('phone-storage').value || undefined);
    if (!devices.length) show('スマホが見つかりません。USBデバッグを有効にして接続してください', true);
    else if (devices.some(item => item.state === 'unauthorized')) show('スマホの画面でUSBデバッグを許可してください', true);
  }
  async function guarded(message, action) {
    busy = true; updateButtons(); show(message);
    try { await action(); } catch (error) { show(error.message, true); } finally { busy = false; updateButtons(); }
  }
  function showStatus(status) {
    running = status.state === 'running'; updateButtons();
    if (status.state === 'idle') return;
    const heading = { running: '転送中', done: '完了', cancelled: '中止しました', error: 'エラー' }[status.state];
    const lines = [`${heading}: 転送 ${status.done} / ${status.total}曲（${gb(status.doneBytes)} / ${gb(status.totalBytes)}）、転送済みのため省略 ${status.existing}曲、プレイリスト ${status.playlists}件`];
    if (status.current && running) lines.push(status.current);
    if (status.message) lines.push(status.message);
    if (status.failed.length) lines.push(`転送失敗 ${status.failed.length}曲:`, ...status.failed);
    if (status.missing.length) lines.push(`PC上にファイルがない曲 ${status.missing.length}曲:`, ...status.missing);
    show(lines.join('\n'), status.state === 'error' || status.failed.length > 0);
    $('phone-progress').max = status.totalBytes || 1; $('phone-progress').value = status.totalBytes ? status.doneBytes : Number(status.state === 'done');
  }
  async function poll() {
    clearTimeout(timer);
    try { showStatus(await request('/api/phone/status')); } catch (error) { show(error.message, true); }
    if (running && dialog.open) timer = setTimeout(poll, 1000);
  }

  $('phone-open').onclick = async () => {
    const checked = new Set(read('ndpl:phonePlaylists', []));
    $('phone-playlists').replaceChildren(...getPlaylists().map(playlist => {
      const label = document.createElement('label'), input = document.createElement('input');
      input.type = 'checkbox'; input.value = playlist.id; input.checked = checked.has(String(playlist.id));
      label.append(input, ` ${playlist.name}（${playlist.songCount}曲）`); return label;
    }));
    $('phone-folder').value = read('ndpl:phoneFolder', ''); $('phone-progress').value = 0;
    dialog.showModal();
    await guarded('スマホを確認中…', async () => { show(''); await refresh(); });
    await poll();
  };
  $('phone-close').onclick = () => dialog.close();
  $('phone-refresh').onclick = () => guarded('スマホを確認中…', async () => { show(''); await refresh(); });
  $('phone-device').onchange = () => fillStorages();
  $('phone-storage').onchange = () => write('ndpl:phoneStorage', $('phone-storage').value);
  $('phone-folder').onchange = () => write('ndpl:phoneFolder', $('phone-folder').value.trim());
  $('phone-playlists').onchange = () => { write('ndpl:phonePlaylists', checkedIds()); updateButtons(); };
  $('phone-all').onclick = () => {
    const inputs = [...$('phone-playlists').querySelectorAll('input')], next = inputs.some(input => !input.checked);
    for (const input of inputs) input.checked = next;
    $('phone-playlists').onchange();
  };
  $('phone-wifi').onclick = () => guarded('接続を切り替え中…', async () => {
    const enable = !device().wifi, result = await post('wifi', { serial: device().serial, enable });
    show(enable ? 'WiFiで接続しました。USBケーブルを外せます' : 'WiFi接続を終了しました'); await refresh(result.serial);
  });
  $('phone-plan').onclick = () => guarded('確認中…', async () => {
    const plan = await post('plan', options());
    const lines = [`保存先: ${plan.base}`, `延べ ${plan.references}曲 → 重複を除いて ${plan.unique}曲`, `転送済み ${plan.existing}曲 / 今回転送 ${plan.transfer}曲（${gb(plan.transferBytes)}）`, `空き ${gb(plan.freeBytes)}${plan.fits ? '' : ' - 容量が足りません'}`];
    if (plan.missing.length) lines.push(`PC上にファイルがない曲 ${plan.missing.length}曲:`, ...plan.missing);
    show(lines.join('\n'), !plan.fits);
  });
  $('phone-start').onclick = async () => {
    await guarded('転送を準備中…', async () => showStatus(await post('sync', options())));
    if (running) poll();
  };
  $('phone-cancel').onclick = async () => { try { await post('cancel'); } catch (error) { show(error.message, true); } };
}
