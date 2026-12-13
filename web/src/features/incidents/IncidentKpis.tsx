import { teacher, type ResourceNode } from '../../api/teacher';

type StationDirectory = Map<string, ResourceNode[] | null>;
type Fact = { status: string; classId: string; resource?: string | null };

export async function readStationDirectory(classes: string[]): Promise<StationDirectory> {
  const entries = await Promise.all([...new Set(classes)].map(async classId => {
    const result = await teacher.resources(classId).catch(() => null);
    return [classId, result?.nodes ?? null] as const;
  }));
  return new Map(entries);
}

export function reportStatus(report: { status: string; feedback?: { verdict: string } | null }) {
  return report.feedback?.verdict || report.status;
}

function stationId(nodes: ResourceNode[], resource: string) {
  const exact = nodes.find(node => node.node_id === resource);
  if (exact?.kind === 'workstation') return exact.node_id;
  if (exact?.kind === 'equipment') {
    return nodes.find(node => node.kind === 'workstation' && node.node_id === exact.parent_id)?.node_id;
  }
  const matches = nodes.filter(node => node.kind === 'workstation' && node.name === resource);
  return matches.length === 1 ? matches[0].node_id : undefined;
}

export function IncidentKpis({ facts, stations, verificationAvailable = true }: {
  facts: Fact[]; stations: StationDirectory; verificationAvailable?: boolean;
}) {
  const affected = new Set<string>();
  for (const fact of facts) {
    const nodes = stations.get(fact.classId);
    if (!nodes || !fact.resource) continue;
    const id = stationId(nodes, fact.resource);
    if (id) affected.add(fact.classId + '/' + id);
  }
  const missingTree = [...stations.values()].includes(null);
  const items = [
    { label: '待核验', value: verificationAvailable ? facts.filter(fact => fact.status === 'student_reported').length : '—',
      detail: verificationAvailable ? '等待教师核验的上报' : '核验明细暂不可用', tone: 'pending' },
    { label: '处理中', value: facts.filter(fact => fact.status === 'open' || fact.status === 'in_progress').length,
      detail: '未关闭的设备报修', tone: 'open' },
    { label: '已关闭', value: facts.filter(fact => fact.status === 'closed').length,
      detail: '已关闭的设备报修', tone: 'closed' },
    { label: '涉及工位数', value: missingTree ? '—' : affected.size,
      detail: missingTree ? '部分资源树暂不可用' : '只计可定位的工位，按工位去重', tone: 'station' },
  ];
  return <dl className="surface incident-kpis" aria-label="异常工单概览">
    {items.map(({ label, value, detail, tone }) => <div key={label} data-tone={tone} title={detail}>
      <dt>{label}</dt><dd>{value}</dd>
    </div>)}
  </dl>;
}
