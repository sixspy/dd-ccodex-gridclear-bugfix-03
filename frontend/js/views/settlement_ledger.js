export const settlementLedgerView = `
<section class="view settlement-ledger" v-if="tab===2">
  <header class="view-head"><h2>结算流水</h2><p class="muted">草案、升正与正式入账</p></header>
  <div class="toolbar">
    <select v-model.number="selectedPeriod"><option v-for="p in periods" :key="p.id" :value="p.id">{{p.period_code}}</option></select>
    <button class="btn accent" v-if="canDispatch" @click="doPostFormal">正式结算回写</button>
    <button class="btn" v-if="canDispatch" @click="doPromote">草案升正</button>
  </div>
  <div class="seal-actions" v-if="canDispatch && board && board.seal_board">
    <span class="pill" :class="board.seal_board.seal_state">{{ board.seal_board.seal_state_label }}</span>
    <template v-if="board.seal_board.seal_state !== 'never_sealed'">
      <button class="btn sm" v-if="board.seal_board.seal_state==='sealed'" @click="doRollbackSeal">回拨封存戳</button>
      <template v-if="board.seal_board.amend_allowed">
        <input v-model.number="amendForm.price_yuan_mwh" type="number" step="0.01" placeholder="新边际价"/>
        <button class="btn sm warn" @click="doAmendMarginal">改边际价</button>
      </template>
      <span class="muted" v-else>封存戳回拨后正式价栏冻结，禁止改价</span>
    </template>
  </div>
  <div class="ledger-summary">
    <span>正式条数 {{ formalCount }}</span>
    <span>草案条数 {{ draftCount }}</span>
    <span>累计电量 {{ totalEnergy }} MWh</span>
  </div>
  <table class="data-table stripe">
    <thead><tr><th>时段</th><th>机组</th><th>电量</th><th>电价</th><th>金额</th><th>性质</th></tr></thead>
    <tbody>
      <tr v-for="row in filteredLedger" :key="row.id" :class="row.entry_kind">
        <td>{{ row.period_code }}</td><td>{{ row.unit_code }}</td>
        <td class="num">{{ row.energy_mwh }}</td><td class="num">{{ row.price_yuan_mwh }}</td>
        <td class="num">{{ row.amount_yuan }}</td><td><span class="pill">{{ row.entry_kind }}</span></td>
      </tr>
    </tbody>
  </table>
</section>`;