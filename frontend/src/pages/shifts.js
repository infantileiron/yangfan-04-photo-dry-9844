import { api } from '../api/workspace.js';
import { bindForm, notice } from '../hooks/forms.js';
import { escapeHtml as e } from '../utils/format.js';

const statusText = {
  pending: '待签发',
  hold: '样本不足·暂缓签发',
  stale: '已过期·待按原样本重算',
  signed: '已签发（依据冻结）',
  approved: '已签发（依据冻结）',
};

function statusBadge(recipe) {
  const variant = recipe.status === 'signed' ? 'approve' : recipe.status === 'stale' ? 'failed' : recipe.status === 'hold' ? 'hold' : 'queued';
  return `<span class="status s-${variant}">${e(statusText[recipe.status] || recipe.status)}</span>`;
}

function recipeCard(recipe, account) {
  const canReview = account.role === 'reviewer';
  const deps = Object.entries(recipe.used_measurements || recipe.basis?.used_measurements || {});
  const options = deps.map(([sample, dep]) =>
    `<option value="${e(sample)}">${e(sample)} · 当前依赖 ${e(dep.value ?? '')}s / v${e(dep.version ?? 1)}</option>`).join('');
  const rows = (recipe.rows || []).map(row => `<tr>
    <td>${e(row.sample_id)}</td><td>${e(row.prediction_s)}</td>
    <td>${e(row.calibration_margin_s ?? row.margin_s)}</td>
    <td><strong>${e(row.recommended_s)}</strong></td>
    <td>${e(row.disposition || '')}</td><td>${e(row.reason || '')}</td>
  </tr>`).join('');
  const signedBasis = recipe.signed_snapshot ? `<p class="muted">签发时计时：${e(JSON.stringify(recipe.signed_snapshot.rows?.map(r => [r.sample_id, r.recommended_s]) || []))}；校准依据已冻结。</p>` : '';
  const actions = recipe.status === 'signed' ? '<p class="notice">已签出；后续更正不会改变本单计时和校准依据。</p>' : `
    <div class="inline-actions">
      <button type="button" data-sign="${e(recipe.id)}" data-version="${e(recipe.aggregate_version || recipe.revision || recipe.version || 1)}"
        ${canReview && recipe.can_sign ? '' : 'disabled'}>签发当前重算版</button>
      <button type="button" data-hold="${e(recipe.id)}" ${canReview ? '' : 'disabled'}>暂缓</button>
    </div>`;
  const correction = recipe.status !== 'signed' && options ? `
    <form class="correction-form" data-recipe="${e(recipe.id)}">
      <label>实测更正
        <select name="sample_id">${options}</select>
      </label>
      <label>新实测秒数<input name="new_value" type="number" min="1" max="180" step="0.1" required></label>
      <label class="check"><input type="checkbox" name="try_old_sign"> 更正与签发同时提交（旧版应被拒绝）</label>
      <button type="submit">提交更正</button>
      <div class="form-error" data-error role="alert"></div>
    </form>` : '';
  return `<article class="card recipe-card" data-recipe-card="${e(recipe.id)}">
    <header><h3>${e(recipe.booth_id || '未命名相亭')} · ${e(recipe.id.slice(0, 8))}</h3>${statusBadge(recipe)}</header>
    <p class="muted">版本 v${e(recipe.revision || recipe.version || 1)} · 原样本 ${e((recipe.original_sample_ids || []).join('、'))}</p>
    ${recipe.hold_reason ? `<p class="warning">${e(recipe.hold_reason)}</p>` : ''}
    ${recipe.stale_reason ? `<p class="warning">该待签配方使用过旧值，已失效；替代重算单：${e(recipe.superseded_by || '')}</p>` : ''}
    <div class="table-wrap"><table><thead><tr><th>样本</th><th>预测</th><th>余量</th><th>建议秒数</th><th>处置</th><th>原因</th></tr></thead><tbody>${rows}</tbody></table></div>
    ${signedBasis}${actions}${correction}
  </article>`;
}

export async function shiftsPage(profile, account) {
  const state = await api.boothState();
  const recipes = Object.values(state.recipes || {}).sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)));
  return {
    html: `<section class="page-head">${headingHtml(profile)}
      <p>按亭使用耐擦复测校准干燥计时。只有首次登记时间早于开班时刻的记录进入本班；隔天补录等晚到记录自动留给后续班次。样本不足仍输出返测试算，配方状态置为暂缓签发。</p>
      <p>实测更正后，用过旧值的待签配方失效并按原样本重算，其他相亭照常签发。更正与签发同时提交时，过期配方不能签出；已经签出的计时和校准依据照旧。</p>
    </section>
    <section class="grid two">
      <form id="retest-form" class="card form-grid">
        <h2>登记复测</h2>
        <label>相亭编号<input name="booth_id" value="JG-P01" required></label>
        <label>样本编号<input name="sample_id" placeholder="JG-H01-01" required></label>
        <label>实测干燥秒数<input name="measured_s" type="number" min="1" max="180" step="0.1" required></label>
        <label>预测秒数（可选）<input name="predicted_s" type="number" step="0.01"></label>
        <label>首次登记时间<input name="registered_at" type="datetime-local" required></label>
        <button type="submit">保存复测</button><div class="form-error" data-error></div>
      </form>
      <form id="recipe-form" class="card form-grid">
        <h2>亭级试算 / 建配方</h2>
        <label>相亭编号<input name="booth_id" value="JG-P01" required></label>
        <label>候选样本编号<input name="sample_id" placeholder="JG-P01" required></label>
        <label>预测秒数<input name="predicted_s" type="number" step="0.01" value="24" required></label>
        <label>校准覆盖率（%）<input name="coverage_pct" type="number" min="50" max="95" value="90" required></label>
        <p class="muted">建单时自动使用已登记且属于该亭的复测。样本不足也会生成试算行，但不能签发。</p>
        <button type="submit">生成试算配方</button><div class="form-error" data-error></div>
      </form>
    </section>
    <section><h2>亭配方与更正/签发一致性</h2>
      <div class="recipe-list">${recipes.map(r => recipeCard(r, account)).join('') || '<div class="empty"><h3>还没有亭级配方</h3><p>先登记 9 条以上复测，再生成配方；不足时也可试算供返测。</p></div>'}</div>
    </section>`,
    mount(root, refresh) {
      const now = new Date(Date.now() - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 16);
      root.querySelector('[name=registered_at]').value = now;
      bindForm(root, 'retest-form', async data => {
        await api.createRetest({
          booth_id: data.get('booth_id'), sample_id: data.get('sample_id'),
          measured_s: Number(data.get('measured_s')),
          predicted_s: data.get('predicted_s') ? Number(data.get('predicted_s')) : undefined,
          registered_at: new Date(data.get('registered_at')).toISOString(),
        });
        notice('复测已登记。'); refresh();
      });
      bindForm(root, 'recipe-form', async data => {
        await api.createBoothRecipe({
          booth_id: data.get('booth_id'), coverage_pct: Number(data.get('coverage_pct')),
          candidates: [{ sample_id: data.get('sample_id'), predicted_s: Number(data.get('predicted_s')) }],
        });
        notice('试算配方已生成。'); refresh();
      });
      root.querySelectorAll('[data-sign]').forEach(button => {
        button.onclick = async () => {
          try {
            await api.signBoothRecipe(button.dataset.sign, { expected_version: Number(button.dataset.version) });
            notice('当前版本已签发，计时与校准依据已冻结。'); refresh();
          } catch (error) { notice(error.message, 'error'); }
        };
      });
      root.querySelectorAll('[data-hold]').forEach(button => {
        button.onclick = async () => {
          const note = window.prompt('请填写暂缓理由（至少 2 个字）', '校准样本不足，先安排返测。');
          if (!note) return;
          try {
            await api.reviewBoothRecipe(button.dataset.hold, { decision: 'hold', note });
            notice('配方已暂缓。'); refresh();
          } catch (error) { notice(error.message, 'error'); }
        };
      });
      root.querySelectorAll('.correction-form').forEach(form => {
        form.addEventListener('submit', async event => {
          event.preventDefault();
          const data = new FormData(form);
          const recipeId = form.dataset.recipe;
          const oldRecipe = recipes.find(r => r.id === recipeId);
          const payload = { sample_id: data.get('sample_id'), new_value: Number(data.get('new_value')) };
          const error = form.querySelector('[data-error]');
          try {
            const result = await api.correctMeasurement(payload);
            if (data.get('try_old_sign') && oldRecipe) {
              try {
                await api.signBoothRecipe(recipeId, { expected_version: oldRecipe.aggregate_version || oldRecipe.revision || 1 });
                notice('更正已提交，旧配方竟然签发成功。', 'error');
              } catch (signError) {
                notice('更正已保存；旧配方按规则不能签出：' + signError.message, 'error');
              }
            } else {
              notice('更正完成，用过旧值的待签配方已失效并生成原样本重算版。');
            }
            refresh();
          } catch (problem) {
            error.textContent = problem.message;
          }
        });
      });
    },
  };
}

function headingHtml(profile) {
  return `<div class="heading"><h1>班次亭配方</h1><p>${e(profile.title)} · 晚到复测与更正一致性</p></div>`;
}
