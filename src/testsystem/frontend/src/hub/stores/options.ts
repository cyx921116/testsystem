/**
 * 筛选下拉与看板拓扑用的产品 / 工站清单（来自主数据接口，云端按当前站点）。
 * 产品 / 工站在控制台上被增删改之后调 ``loadOptions(true)`` 重新取。
 */
import { reactive } from "vue";
import { api } from "../../lib/api";
import type { HubProduct, HubStation } from "../types";

export const hubOptions = reactive({
  products: [] as HubProduct[],
  stations: [] as HubStation[],
});

let loaded = false;
let sequence = 0;

/** 取一次产品 / 工站清单；``force`` 为假且已经取过时不重复请求。后发的请求覆盖先发的（连续换站点时用最新的）。 */
export async function loadOptions(force = false): Promise<void> {
  if (!force && loaded) return;
  const ticket = ++sequence;
  try {
    const [products, stations] = await Promise.all([
      api<{ items: HubProduct[] }>("/api/mes/products"),
      api<{ items: HubStation[] }>("/api/mes/stations"),
    ]);
    if (ticket !== sequence) return;
    hubOptions.products = dedupe(products.items, (item) => item.code);
    hubOptions.stations = dedupe(stations.items, (item) => item.code);
    loaded = true;
  } catch {
    // 取不到（服务重启中）：下拉先留空；连通状态由顶栏提示，这里不再弹提示
  }
}

/** 云端“全部站点”时同一个编号会在多个站点各出现一次，下拉里只留一条 */
function dedupe<T>(items: T[], key: (item: T) => string): T[] {
  const seen = new Set<string>();
  return items.filter((item) => {
    const value = key(item);
    if (seen.has(value)) return false;
    seen.add(value);
    return true;
  });
}
