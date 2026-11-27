// Most exposed farms: registered MW x cloud %. Ties (common on overcast days, when many farms sit at 100 %)
// go to the farm producing least for its size, i.e. the one most hit right now.
export function rankFarms(farms, region, top = 5) {
  return farms
    .filter((f) => region === 'ALL' || f.region === region)
    .sort((a, b) => b.exposed_mw - a.exposed_mw || (a.capacity_factor_pct ?? 0) - (b.capacity_factor_pct ?? 0))
    .slice(0, top);
}
