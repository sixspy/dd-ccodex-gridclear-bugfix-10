export const auditView = `
<section class="view audit" v-if="tab===9">
  <header class="view-head"><h2>操作审计</h2><p class="muted">关闸、出清、封存、结算与曲线回退/缓存失效留痕</p></header>
  <div class="toolbar audit-toolbar">
    <select v-model="auditActionFilter" aria-label="按动作筛选审计">
      <option v-for="a in auditActionOptions" :key="a" :value="a">{{ a === '全部' ? '全部动作' : a }}</option>
    </select>
    <span class="muted audit-count">共 {{ filteredAuditRows.length }} 条</span>
  </div>
  <ul class="audit-feed">
    <li v-for="a in filteredAuditRows" :key="a.id">
      <time>{{ a.created_at }}</time>
      <strong>{{ a.actor }}</strong>
      <span class="action-tag" :class="auditRowClass(a.action)">{{ a.action }}</span>
      <code>{{ a.target }}</code>
    </li>
  </ul>
</section>`;
