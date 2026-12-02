const ViewCutShip = {
  emits: ["msg"],
  data() {
    return {
      desk: null,
      reels: [],
      form: { order_code: "", reel_id: null, cut_m: 100, dest: "", note: "", mode: "formal" },
      overcut: false,
    };
  },
  computed: {
    selectedReel() {
      return this.reels.find((r) => r.id === Number(this.form.reel_id)) || null;
    },
    cutState() {
      if (!this.selectedReel || this.form.cut_m === "" || this.form.cut_m === null) {
        return { overcut: false, residual: null, label: "请选择卷盘并填写裁切米" };
      }
      const residual = Number(this.selectedReel.residual_m);
      const cut = Number(this.form.cut_m);
      if (!Number.isFinite(cut) || cut <= 0) {
        return { overcut: true, residual, label: "裁切米必须是大于零的有效数值" };
      }
      if (cut > residual + 1e-9) {
        return { overcut: true, residual, label: `超切拦截：裁切 ${cut} 米超过卷盘余长 ${residual} 米，禁止落正式发运` };
      }
      return { overcut: false, residual, label: `余长充足：裁切后余长 ${(residual - cut).toFixed(2)} 米` };
    },
  },
  async mounted() {
    await this.reload();
  },
  methods: {
    async reload() {
      try {
        this.desk = (await RopeApi.cutDesk()).data;
        this.reels = (await RopeApi.reels()).items || [];
      } catch (e) {
        this.$emit("msg", e.message);
      }
    },
    async create() {
      // 前端闸：同屏余长与裁切米数值比对，超切不放行，杜绝成功假绿
      const state = this.cutState;
      if (state.overcut) {
        this.overcut = true;
        this.$emit("msg", state.label);
        return;
      }
      try {
        await RopeApi.cutCreate({
          order_code: this.form.order_code,
          reel_id: Number(this.form.reel_id),
          cut_m: Number(this.form.cut_m),
          dest: this.form.dest,
          note: this.form.note,
          mode: this.form.mode,
        });
        this.overcut = false;
        this.$emit("msg", "发运单已提交");
        await this.reload();
      } catch (e) {
        // 后端同事务闸兜底（并发余长变化），失败如实报错、不刷假成功
        this.overcut = true;
        this.$emit("msg", e.message);
      }
    },
    async promote(id) {
      try {
        await RopeApi.cutPromote(id);
        this.$emit("msg", "影子发运已升正");
        await this.reload();
      } catch (e) {
        this.$emit("msg", e.message);
      }
    },
  },
  template: `
  <div>
    <div class="panel">
      <h2>裁切发运</h2>
      <p style="color:#9aadc2">唯一写路径（路径甲）：余长充足才在同一事务内落正式单并扣余长；超切整笔拒绝，正式区零新增、余长不改。</p>
      <div class="row">
        <label>单号<input v-model="form.order_code"/></label>
        <label>卷盘
          <select v-model="form.reel_id">
            <option :value="null">选择</option>
            <option v-for="r in reels" :key="r.id" :value="r.id">{{ r.reel_code }} 余{{ r.residual_m }}</option>
          </select>
        </label>
        <label>裁切米<input type="number" v-model.number="form.cut_m"/></label>
        <label>去向<input v-model="form.dest"/></label>
        <label>模式
          <select v-model="form.mode"><option value="formal">正式</option><option value="shadow">影子</option></select>
        </label>
        <button class="btn" @click="create">提交</button>
      </div>
      <p v-if="selectedReel" :class="['cut-hint', cutState.overcut ? 'cut-bad' : 'cut-ok']">
        同屏对账：所选卷盘余长 <strong>{{ cutState.residual }}</strong> 米 / 裁切 {{ form.cut_m }} 米 —— {{ cutState.label }}
      </p>
    </div>
    <div class="panel" v-if="desk">
      <h2>正式发运 · 合计 {{ desk.total_cut_m }} 米</h2>
      <table>
        <thead><tr><th>单号</th><th>卷盘</th><th>米</th><th>去向</th></tr></thead>
        <tbody>
          <tr v-for="o in desk.formal" :key="o.id">
            <td>{{ o.order_code }}</td><td>{{ o.reel_id }}</td><td>{{ o.cut_m }}</td><td>{{ o.dest }}</td>
          </tr>
        </tbody>
      </table>
      <h2 style="margin-top:14px">影子发运</h2>
      <table>
        <thead><tr><th>单号</th><th>卷盘</th><th>米</th><th></th></tr></thead>
        <tbody>
          <tr v-for="o in desk.shadow" :key="o.id">
            <td>{{ o.order_code }}</td><td>{{ o.reel_id }}</td><td>{{ o.cut_m }}</td>
            <td><button class="btn secondary" @click="promote(o.id)">升正</button></td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>`,
};
