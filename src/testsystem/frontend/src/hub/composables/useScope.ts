/**
 * 统计页共用的筛选状态：时间范围 + 产品 + 工站，写进地址栏（发链接就是同一组条件）。
 * ``key`` 交给 usePolling 当触发条件：三者或站点（云端）一变就立刻重新拉取。
 */
import { ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { hubConsole } from "../stores/console";
import { loadOptions } from "../stores/options";
import type { RangeKey } from "../types";

const RANGES: RangeKey[] = ["today", "24h", "7d", "30d"];

export function useScope() {
  const route = useRoute();
  const router = useRouter();
  const fromQuery = (name: string) => String(route.query[name] || "");
  const asked = fromQuery("range") as RangeKey;

  const range = ref<RangeKey>(RANGES.includes(asked) ? asked : "today");
  const product = ref(fromQuery("product"));
  const station = ref(fromQuery("station"));

  watch([range, product, station], () => {
    // 其余查询参数（比如测试项页面选中的测试项）原样留着
    void router.replace({
      query: { ...route.query, range: range.value, product: product.value || undefined, station: station.value || undefined },
    });
  });
  void loadOptions(true);

  const key = () => [range.value, product.value, station.value, hubConsole.scope];
  return { range, product, station, key };
}
