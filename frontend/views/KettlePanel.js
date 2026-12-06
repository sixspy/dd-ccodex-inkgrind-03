(function (global) {
  const { defineComponent, ref, reactive, onMounted } = Vue;

  const ECC_TOL_MM = 0.5;

  function alignmentValid(k) {
    return !!(
      k &&
      k.aligned &&
      k.pin_seated &&
      k.eccentricity_mm != null &&
      Number(k.eccentricity_mm) <= ECC_TOL_MM
    );
  }

  global.KettlePanel = defineComponent({
    template: `
      <div class="panel-page">
        <h2 style="margin-top:0">分散釜与投料</h2>
        <p class="lot-meta">
          主链路：<strong>分散釜未对中禁记投料湿重</strong>。对中灯灭 / 销钉未到位 / 偏心超差时，
          正式湿重格保持横线；投料条克数只能进「影子草稿袋（未对中）」，对中回执有效且班次印章匹配后才许原子升正。
          清洗完成与粘度读数都不能顶替对中回执。
          <span v-if="me">当前会话：{{ me.display_name }} · <span class="tag" :class="me.shift === 'day' ? 'warn' : 'ok'">{{ me.shift_label }}印章</span></span>
        </p>
        <div class="panel-grid">
          <div class="panel-card" v-for="k in kettles" :key="k.kettle_no">
            <h3>{{ k.label }}（{{ k.kettle_no }}）</h3>
            <div class="tag-row">
              <span class="tag" :class="k.aligned ? 'ok' : 'warn'">对中灯 {{ k.aligned ? '亮' : '灭' }}</span>
              <span class="tag" :class="k.pin_seated ? 'ok' : 'warn'">对中销钉 {{ k.pin_seated ? '已插到位' : '未插到位' }}</span>
              <span class="tag" :class="eccClass(k)">偏心量 {{ k.eccentricity_mm == null ? '—' : k.eccentricity_mm + ' mm' }}</span>
              <span class="tag" :class="k.solvent_valve_ok ? 'ok' : 'warn'">溶剂阀</span>
              <span class="tag" :class="k.wash_complete ? 'ok' : 'warn'">清洗完成</span>
            </div>
            <p class="lot-meta">
              上一色相：{{ k.last_wash_hue || '—' }} · 占用批次 {{ k.occupied_lot_id || '空闲' }}
              <span v-if="details[k.kettle_no] && details[k.kettle_no].latest_receipt">
                · 最新对中回执 {{ details[k.kettle_no].latest_receipt.receipt_no }}（{{ details[k.kettle_no].latest_receipt.shift_stamp }}）
              </span>
            </p>

            <div class="weight-cell" :class="{ locked: !alignmentValid(k) }">
              <span class="weight-cell-label">正式湿重格</span>
              <strong class="weight-cell-value">{{ wetCell(k) }}</strong>
              <span class="lot-meta" v-if="!alignmentValid(k)">对中未完成，不显示克数（投料条保持空白口径）</span>
              <span class="lot-meta" v-else>已入账正式湿重合计 {{ Number(k.formal_wet_g || 0).toFixed(1) }} g（{{ k.formal_feed_count || 0 }} 笔）</span>
            </div>

            <div class="receipt-box">
              <h4>对中回执（灯 / 销钉 / 偏心量记在本页）</h4>
              <div class="field">
                <label class="lot-meta"><input type="checkbox" v-model="alignForms[k.kettle_no].aligned" /> 对中灯亮（刮刀已归中）</label>
              </div>
              <div class="field">
                <label class="lot-meta"><input type="checkbox" v-model="alignForms[k.kettle_no].pin_seated" /> 对中销钉插到位</label>
              </div>
              <div class="field">
                <label>偏心量 mm（容差 {{ ECC_TOL_MM }}）</label>
                <input type="number" step="0.01" min="0" max="20" v-model.number="alignForms[k.kettle_no].eccentricity_mm" />
              </div>
              <div class="field">
                <label>交接备注</label>
                <input type="text" v-model="alignForms[k.kettle_no].note" placeholder="如：刮刀偏心 1.6mm，重新归中后 0.2mm" />
              </div>
              <button class="btn primary" @click="submitAlignment(k)">提交对中回执</button>
            </div>

            <div class="feed-box">
              <h4>投料登记</h4>
              <div class="field">
                <label>批次 ID</label>
                <input type="number" v-model.number="feedForms[k.kettle_no].lot_id" />
              </div>
              <div class="field">
                <label>通道</label>
                <select v-model="feedForms[k.kettle_no].channel">
                  <option value="A">A 路</option>
                  <option value="B">B 路</option>
                </select>
              </div>
              <div class="field">
                <label>投料条湿重 g</label>
                <input type="number" step="0.1" v-model.number="feedForms[k.kettle_no].wet_weight_g" />
              </div>
              <div class="field">
                <label>溶剂减重 g</label>
                <input type="number" step="0.1" v-model.number="feedForms[k.kettle_no].solvent_reduction_g" />
              </div>
              <button class="btn primary" @click="submitFormalFeed(k)">甲 · 登记正式湿重（须对中）</button>
              <button class="btn" style="margin-left:6px" @click="submitDraft(k)">乙 · 记入影子草稿袋</button>
              <button class="btn" style="margin-left:6px" @click="completeWash(k.kettle_no)">标记清洗完成</button>
              <p class="lot-meta" style="margin-top:4px">清洗完成只更新清洗闸，不会点亮对中灯。</p>
            </div>

            <div class="draft-bag" v-if="bagOf(k).length">
              <h4>影子草稿袋（未对中 · 不入正式账 · 不上看板最近投料）</h4>
              <table class="table-mini">
                <tr v-for="d in bagOf(k)" :key="d.id">
                  <td>
                    <span class="tag" :class="d.alignment_state === '已升正' ? 'ok' : 'warn'">{{ d.alignment_state }}</span>
                  </td>
                  <td>{{ d.wet_label }}</td>
                  <td class="lot-meta">{{ d.draft_no }} · {{ d.channel }} 路 · {{ d.shift_stamp }}</td>
                  <td>
                    <button class="btn" :disabled="d.alignment_state === '已升正'" @click="promote(k, d)">原子升正</button>
                  </td>
                </tr>
              </table>
            </div>

            <div class="formal-feed-list" v-if="feedsOf(k).length">
              <h4>最近正式湿重分录</h4>
              <table class="table-mini">
                <tr><th>通道</th><th>湿重</th><th>班次印章</th><th>状态</th></tr>
                <tr v-for="f in feedsOf(k)" :key="f.id">
                  <td>{{ f.channel }} 路</td>
                  <td>{{ Number(f.wet_weight_g).toFixed(1) }} g</td>
                  <td>{{ f.shift_stamp || '夜班' }}</td>
                  <td><span class="tag ok">{{ f.account_status || '已入账' }}</span></td>
                </tr>
              </table>
            </div>
          </div>
        </div>
        <p v-if="message" class="error-banner" style="margin-top:1rem" :class="{ 'ok-banner': messageOk }">{{ message }}</p>
      </div>
    `,
    setup() {
      const kettles = ref([]);
      const details = reactive({});
      const feedForms = reactive({});
      const alignForms = reactive({});
      const message = ref("");
      const messageOk = ref(false);
      const me = ref(null);

      function flash(text, ok) {
        message.value = text;
        messageOk.value = !!ok;
      }

      function seedForms(k) {
        if (!feedForms[k.kettle_no]) {
          feedForms[k.kettle_no] = {
            lot_id: k.occupied_lot_id || (k.kettle_no === 3 ? "" : 1),
            channel: "A",
            wet_weight_g: k.kettle_no === 3 ? 128.5 : 120,
            solvent_reduction_g: 8,
            same_pen_aligned: true,
          };
        }
        if (!alignForms[k.kettle_no]) {
          alignForms[k.kettle_no] = {
            aligned: !!k.aligned,
            pin_seated: !!k.pin_seated,
            eccentricity_mm: k.eccentricity_mm == null ? 0 : Number(k.eccentricity_mm),
            note: "",
          };
        }
      }

      async function load() {
        const data = await InkApi.kettles();
        kettles.value = data.kettles || [];
        kettles.value.forEach(seedForms);
        await Promise.all(
          kettles.value.map(async (k) => {
            try {
              details[k.kettle_no] = await InkApi.kettleDetail(k.kettle_no);
            } catch (e) {
              details[k.kettle_no] = { kettle: k, recent_feeds: [], draft_bag: [], latest_receipt: null };
            }
          })
        );
      }

      function bagOf(k) {
        return (details[k.kettle_no] && details[k.kettle_no].draft_bag) || [];
      }
      function feedsOf(k) {
        return (details[k.kettle_no] && details[k.kettle_no].recent_feeds) || [];
      }
      function eccClass(k) {
        return k.eccentricity_mm != null && Number(k.eccentricity_mm) > ECC_TOL_MM ? "warn" : "ok";
      }
      function wetCell(k) {
        if (!alignmentValid(k)) return "—";
        if (!k.formal_feed_count) return "—";
        return Number(k.formal_wet_g || 0).toFixed(1) + " g";
      }

      async function submitAlignment(k) {
        message.value = "";
        const form = alignForms[k.kettle_no];
        try {
          const res = await InkApi.alignKettle(k.kettle_no, {
            aligned: !!form.aligned,
            pin_seated: !!form.pin_seated,
            eccentricity_mm: Number(form.eccentricity_mm || 0),
            note: form.note || "",
          });
          flash(
            "釜 " + k.kettle_no + " 对中回执已写入：" + (res.receipt && res.receipt.receipt_no) +
              "（" + (res.receipt && res.receipt.shift_stamp) + "印章）",
            true
          );
          await load();
        } catch (e) {
          flash(e.message, false);
        }
      }

      async function submitFormalFeed(k) {
        message.value = "";
        const form = feedForms[k.kettle_no];
        try {
          const res = await InkApi.feed(k.kettle_no, {
            lot_id: Number(form.lot_id),
            channel: form.channel,
            wet_weight_g: Number(form.wet_weight_g),
            solvent_reduction_g: Number(form.solvent_reduction_g || 0),
            same_pen_aligned: true,
          });
          flash("釜 " + k.kettle_no + " 甲径正式湿重已入账（" + res.feed.wet_weight_g + "g）", true);
          await load();
        } catch (e) {
          flash("甲径被闸：" + e.message, false);
          await load();
        }
      }

      async function submitDraft(k) {
        message.value = "";
        const form = feedForms[k.kettle_no];
        try {
          const res = await InkApi.feedDraft(k.kettle_no, {
            lot_id: Number(form.lot_id),
            channel: form.channel,
            wet_weight_g: Number(form.wet_weight_g),
            solvent_reduction_g: Number(form.solvent_reduction_g || 0),
            same_pen_aligned: true,
            note: "投料条湿重入影子草稿袋（未对中）",
          });
          flash(
            "已入影子草稿袋：" + res.draft.wet_label + "；看板仍为未入账，最近投料不显示这笔",
            true
          );
          await load();
        } catch (e) {
          flash("草稿登记失败：" + e.message, false);
        }
      }

      async function promote(k, d) {
        message.value = "";
        try {
          const res = await InkApi.promoteDraft(d.id);
          flash(
            "草稿 " + d.draft_no + " 已原子升正：正式湿重 " + res.formal_feed.wet_weight_g +
              "g（" + res.formal_feed.shift_stamp + "印章），看板转为已入账",
            true
          );
          await load();
        } catch (e) {
          flash("升正被拒：" + e.message, false);
          await load();
        }
      }

      async function completeWash(kettleNo) {
        message.value = "";
        try {
          await InkApi.washComplete(kettleNo);
          flash("釜 " + kettleNo + " 清洗完成已记录；注意：清洗完成不能当作对中回执，对中灯仍以对中回执为准。", true);
          await load();
        } catch (e) {
          flash(e.message, false);
        }
      }

      onMounted(async () => {
        try {
          me.value = await InkApi.me();
        } catch (e) {
          me.value = null;
        }
        await load();
      });

      return {
        kettles,
        details,
        feedForms,
        alignForms,
        message,
        messageOk,
        me,
        ECC_TOL_MM,
        alignmentValid,
        bagOf,
        feedsOf,
        eccClass,
        wetCell,
        submitAlignment,
        submitFormalFeed,
        submitDraft,
        promote,
        completeWash,
      };
    },
  });
})(window);
