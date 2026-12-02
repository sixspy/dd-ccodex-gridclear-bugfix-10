export const bidCurvesView = `
<section class="view bid-curves" v-if="tab===1">
  <header class="view-head"><h2>申报曲线</h2><p class="muted">机组分段报价、量价叠加与曲线版本回退</p></header>
  <select v-model.number="selectedPeriod" @change="onBidPeriodChange"><option v-for="p in periods" :key="p.id" :value="p.id">{{p.period_code}}</option></select>

  <div class="curve-cache-panel" v-if="curveCacheMap[selectedPeriod]">
    <div class="cc-head">
      <span class="cc-title">曲线版本 / 出清缓存世代</span>
      <span class="cc-badge" :class="curveBadgeClass(selectedPeriod)"
            :data-aligned="String(curveCacheMap[selectedPeriod].cache.aligned)"
            :data-generation="curveCacheMap[selectedPeriod].cache.cache_generation">{{ curveBadgeText(selectedPeriod) }}</span>
    </div>
    <div class="cc-meta">
      <span>正式版本 <strong>v{{ curveCacheMap[selectedPeriod].active_version.version_no }}</strong>（{{ curveKindText(curveCacheMap[selectedPeriod].active_version.kind) }}<template v-if="curveCacheMap[selectedPeriod].active_version.based_on_version"> · 基于 v{{ curveCacheMap[selectedPeriod].active_version.based_on_version }}</template>）</span>
      <span>缓存世代 <strong>gen{{ curveCacheMap[selectedPeriod].cache.cache_generation }}</strong></span>
      <span>已服务 v{{ curveCacheMap[selectedPeriod].cache.served_curve_version || '—' }} / gen{{ curveCacheMap[selectedPeriod].cache.served_generation || '—' }}</span>
      <span class="cc-key">互斥键 <code>{{ curveCacheMap[selectedPeriod].cache.mutex_key }}</code></span>
    </div>
    <div class="cc-actions" v-if="canTrade">
      <input v-model="curveReason" class="cc-reason" placeholder="版本说明 / 回退原因（留空使用默认）"/>
      <button class="btn sm" type="button" @click="publishCurveVersion">发布当前曲线为新版本</button>
      <button class="btn warn sm" type="button" @click="doRollbackCurve">回退到上一版本（同事务清缓存）</button>
      <button class="btn ghost sm" type="button" @click="verifyCurveCache">核对缓存世代</button>
      <button class="btn ghost sm" type="button" @click="rebuildCurveCache">重建缓存</button>
    </div>
    <p class="cc-hint">回退与缓存失效捆在同一数据库提交：缓存失效失败则整段事务失败、正式曲线无脏回退；曲线版本号与出清缓存世代对齐前，正式出清闸门拦截，演算不会静默读旧点。</p>
    <p class="cc-verify" v-if="curveVerify">{{ curveVerify }}</p>
  </div>

  <div class="bid-grid">
    <article v-for="g in bidGroups" :key="g.unit" class="bid-card">
      <h3>{{ g.unit }} <span class="fuel">{{ g.fuel }}</span></h3>
      <ul class="seg-list">
        <li v-for="s in g.segments" :key="s.segment_no">
          <span class="seg-no">段{{ s.segment_no }}</span>
          <span class="price">{{ s.price_yuan_mwh }} 元/MWh</span>
          <span class="qty">{{ s.quantity_mwh }} MWh</span>
        </li>
      </ul>
      <div class="mini-bar">
        <div v-for="s in g.segments" :key="'b'+s.segment_no" class="bar-fill" :style="{width: barWidth(s.quantity_mwh)+'%'}"></div>
      </div>
    </article>
  </div>
  <form v-if="canTrade" class="bid-form" @submit.prevent="submitBid">
    <h4>追加报价段</h4>
    <input v-model="bidForm.unit_code" placeholder="机组编码"/>
    <input v-model.number="bidForm.segment_no" type="number" min="1"/>
    <input v-model.number="bidForm.price_yuan_mwh" type="number" step="0.01"/>
    <input v-model.number="bidForm.quantity_mwh" type="number" step="0.01"/>
    <button class="btn">提交</button>
  </form>
</section>`;
