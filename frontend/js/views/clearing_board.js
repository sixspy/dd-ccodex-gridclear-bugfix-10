export const clearingBoardView = `
<section class="view clearing-board" v-if="tab===0">
  <header class="view-head"><h2>出清看板</h2><p class="muted">边际电价、叠供阶梯、缓存世代闸门与演算痕迹</p></header>
  <div class="toolbar">
    <select v-model.number="selectedPeriod" @change="loadPeriodBoard">
      <option v-for="p in periods" :key="p.id" :value="p.id">{{ p.trade_date }} {{ p.period_code }}</option>
    </select>
    <button class="btn accent" v-if="canDispatch" @click="doCloseGate">关申报闸</button>
    <button class="btn" v-if="canDispatch" @click="doFormalRun">正式出清</button>
    <button class="btn ghost" v-if="canDispatch" @click="doTrialRun">试算出清</button>
    <button class="btn" v-if="canDispatch" @click="doSealLatest">封存最近快照</button>
  </div>
  <div class="cache-gate" :class="cacheGateClass(selectedPeriod)" v-if="curveCacheMap[selectedPeriod]">
    <span class="cg-dot"></span>
    <span class="cg-text">曲线 v{{ curveCacheMap[selectedPeriod].active_version.version_no }} · 缓存世代 gen{{ curveCacheMap[selectedPeriod].cache.cache_generation }} · <strong>{{ curveBadgeText(selectedPeriod) }}</strong></span>
    <span class="cc-badge" :class="curveBadgeClass(selectedPeriod)">{{ curveCacheMap[selectedPeriod].cache.aligned ? '闸门放行' : '闸门拦截' }}</span>
    <button class="btn ghost sm" type="button" v-if="canDispatch" @click="verifyCurveCache">核对缓存</button>
    <button class="btn ghost sm" type="button" v-if="canDispatch" @click="rebuildCurveCache">重建缓存</button>
  </div>
  <div class="kpi-grid" v-if="board">
    <motion-card v-for="k in boardKpis" :key="k.label" :label="k.label" :value="k.value"/>
  </div>
  <svg class="merit-svg" viewBox="0 0 480 200" v-if="meritPolyline">
    <polyline :points="meritPolyline" fill="none" stroke="#48f2b5" stroke-width="2"/>
  </svg>
  <table class="data-table"><thead><tr><th>时间</th><th>模式</th><th>边际价</th><th>出清量</th><th>曲线版本/缓存世代</th></tr></thead>
    <tbody><tr v-for="r in clearingRuns" :key="r.id"><td>{{r.created_at}}</td><td>{{r.run_mode}}</td><td class="num">{{r.marginal_price}}</td><td class="num">{{r.total_cleared_mwh}}</td><td class="num">{{ runCacheLabel(r) }}</td></tr></tbody>
  </table>
</section>`;
