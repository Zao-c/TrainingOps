import { useEffect, useRef } from 'react';
import { init, use } from 'echarts/core';
import { BarChart } from 'echarts/charts';
import { GridComponent, LegendComponent, TooltipComponent } from 'echarts/components';
import { CanvasRenderer } from 'echarts/renderers';
import type { Day } from '../../api/management';

use([BarChart, GridComponent, LegendComponent, TooltipComponent, CanvasRenderer]);

export default function TrendChart({ days }: { days: Day[] }) {
  const target = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!target.current) return;
    const chart = init(target.current);
    chart.setOption({
      color: ['#ae8248', '#0F766E'],
      tooltip: { trigger: 'axis', renderMode: 'richText' },
      legend: { bottom: 0 },
      grid: { left: 46, right: 24, top: 18, bottom: 62 },
      xAxis: { type: 'category', data: days.map(day => day.date), axisLabel: { hideOverlap: true } },
      yAxis: { type: 'value', minInterval: 1 },
      series: [
        { name: '预约', type: 'bar', data: days.map(day => day.bookings), barMaxWidth: 38 },
        { name: '实际用机', type: 'bar', data: days.map(day => day.usage), barMaxWidth: 38 },
      ],
    });
    const size = new ResizeObserver(() => chart.resize());
    size.observe(target.current);
    return () => { size.disconnect(); chart.dispose(); };
  }, [days]);
  return <div className="manage-chart" ref={target} role="img" aria-label="预约和实际用机按日对比图" />;
}
