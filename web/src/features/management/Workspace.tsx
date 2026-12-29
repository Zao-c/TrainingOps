import { lazy, Suspense, useCallback, useState, type ReactNode } from 'react';
import { Alert, Button, Card, Empty, Form, Input, Modal, Result, Select, Space, Spin, Table, Tabs, Tag } from 'antd';
import { ArrowRightOutlined, BarChartOutlined, CalendarOutlined, CheckCircleOutlined, ThunderboltOutlined, ToolOutlined } from '@ant-design/icons';
import { Link, useParams, useSearchParams } from 'react-router-dom';
import { ApiError } from '../../api/client';
import { management, query, type Answer, type AuditEvent, type Day, type Grant, type Scope, type Usage } from '../../api/management';
import { practice } from '../../api/practice';
import { useResource } from '../../app/useResource';
import { IncidentKpis, readStationDirectory, reportStatus } from '../incidents/IncidentKpis';
import { managementNav } from './nav';
import './workspace.css';

const TrendChart = lazy(() => import('./TrendChart'));
const pageSize = 15;
const formatRate = (value: number | null) => value === null ? '暂无分母' : value.toLocaleString('zh-CN', { maximumFractionDigits: 2 }) + '%';
const dateTime = (value: string) => value ? value.replace('T', ' ').slice(0, 19) : '—';
const auditLink = (id: string) => <Link to={'/manage/audit' + query({ record_id: id })}>{id}</Link>;
const classQuery = (class_id: string) => query({ class_id });
const statusLabels: Record<string, string> = {
  pending: '待审批', approved: '已批准', rejected: '已驳回', cancelled: '已取消',
  in_use: '使用中', completed: '已完成', released: '已释放', open: '待处理',
  closed: '已关闭', student_reported: '待核验', teacher_verified: '已核验', needs_revision: '需修改', in_progress: '处理中',
};
const pendingStatuses = ['open', 'pending', 'student_reported', 'in_progress'];
const confirmedStatuses = ['approved', 'in_use', 'completed', 'released', 'closed', 'teacher_verified'];
const statusTag = (value: string) => {
  const tone = pendingStatuses.includes(value) ? 'pending' : confirmedStatuses.includes(value) ? 'confirmed' : 'neutral';
  return <Tag className={'status-tag status-' + tone}>{statusLabels[value] || value}</Tag>;
};
const pendingFirst = (a: { status: string }, b: { status: string }) =>
  Number(pendingStatuses.includes(b.status)) - Number(pendingStatuses.includes(a.status));

function Data<T>({ resourceKey, load, children }: { resourceKey: string; load: () => Promise<T>; children: (data: T) => ReactNode }) {
  const { result, retry } = useResource(resourceKey, load);
  if (!result) return <div className="manage-loading" role="status"><Spin /> 正在读取业务数据</div>;
  if ('error' in result) return <Alert showIcon type="error" message={errorText(result.error)}
    action={<Button onClick={retry}>重试</Button>} />;
  return children(result.data);
}

function errorText(error: unknown) {
  if (error instanceof ApiError) {
    if (error.status === 403) return '当前账号无权访问这个范围。';
    if (error.status === 400) return '请检查查询条件或操作参数。';
  }
  return '暂时无法完成请求，请重试。';
}

function ScopeNotice({ scope }: { scope: Scope }) {
  return scope.partial ? <Alert showIcon type="warning" message="部分班级归属无法确认，已排除这些班级的业务记录。" /> : null;
}

const trendColumns = [
  { title: '日期', dataIndex: 'date' },
  { title: '预约', dataIndex: 'bookings' },
  { title: '实际用机', dataIndex: 'usage' },
];

function Trends({ days }: { days: Day[] }) {
  return <Card title={<h2><BarChartOutlined /> 预约与实际用机</h2>} extra={<span className="manage-muted">按活动日期</span>}>
    {days.length ? <>
      <Suspense fallback={<Spin />}><TrendChart days={days} /></Suspense>
      <details className="manage-trend-data"><summary>查看每日数据</summary>
        <Table size="small" rowKey="date" dataSource={days} columns={trendColumns} pagination={{ pageSize: 10 }} />
      </details>
    </> : <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="此范围暂无预约或用机记录" />}
  </Card>;
}

function Overview({ classId }: { classId: string }) {
  const load = useCallback(async () => {
    const [summary, trend] = await Promise.all([management.summary({ class_id: classId }), management.trends({ class_id: classId })]);
    return { summary, trend };
  }, [classId]);
  return <Data resourceKey={classId} load={load}>{({ summary, trend }) => {
    const [equipment, tasks, incidents] = summary.cards;
    const cards = [
      ['设备预约', equipment.secondary.bookings, '申请记录 · 含各审批状态', 'equipment', CalendarOutlined],
      ['实际用机', equipment.primary, '已登记的设备使用事实', 'equipment', ThunderboltOutlined],
      ['任务完成率', formatRate(tasks.secondary.rate), `${tasks.primary} / ${tasks.secondary.denominator} 个学生任务配对`, 'tasks', CheckCircleOutlined],
      ['维修与异常', incidents.primary, `报修 ${incidents.secondary.repair_tickets} · 异常 ${incidents.secondary.anomaly_reports}`, 'incidents', ToolOutlined],
    ] as const;
    return <>
      <ScopeNotice scope={summary.scope} />
      <section className="manage-metrics" aria-label="关键运营指标">
        {cards.map(([label, value, note, path, Icon]) => <Link key={label} className="manage-metric"
          to={'/manage/' + path + (path === 'equipment' ? query({ class_id: classId, mode: label === '实际用机' ? 'usage' : '' }) : classQuery(classId))}>
          <span className="manage-icon"><Icon /></span><span className="manage-metric-label">{label}</span>
          <strong>{value}</strong><small>{note}</small><ArrowRightOutlined className="manage-metric-arrow" />
        </Link>)}
      </section>
      <div className="manage-overview"><Trends days={trend.days} />
        <Card title={<h2>统计口径</h2>}>
          <dl className="manage-definitions">
            <dt>设备利用率</dt><dd>{equipment.utilization.rate === null ? '暂不可计算，缺少' + equipment.utilization.missing : formatRate(equipment.utilization.rate)}</dd>
            <dt>任务完成率</dt><dd>已提交任务数 ÷ 应提交任务数</dd>
            <dt>日期</dt><dd>预约日期 / 开始用机日期</dd>
          </dl>
          <Link to="/manage/ask">打开运营问数 <ArrowRightOutlined /></Link>
        </Card>
      </div>
    </>;
  }}</Data>;
}

const bookingColumns = [
  { title: '预约编号', dataIndex: 'booking_id', render: auditLink }, { title: '班级', dataIndex: 'class_id' },
  { title: '设备或场地', dataIndex: 'equipment_id' }, { title: '预约日期', dataIndex: 'booking_date' },
  { title: '时段', dataIndex: 'time_slot' }, { title: '状态', dataIndex: 'status', render: statusTag },
  { title: '训练运行', dataIndex: 'training_run_id' },
];
const usageColumns = [
  { title: '用机编号', dataIndex: 'usage_id', render: (id: string, row: Usage) => row.booking_id ? auditLink(id) : id },
  { title: '班级', dataIndex: 'class_id' }, { title: '设备', dataIndex: 'equipment_id' },
  { title: '开始时间', dataIndex: 'started_at', render: dateTime },
  { title: '来源', dataIndex: 'source', render: (value: string) => ({ booking_start: '预约上机', manual_open_lab: '手工开放' })[value] || value },
  { title: '关联预约', dataIndex: 'booking_id', render: (id: string) => id ? auditLink(id) : '无预约' },
  { title: '状态', dataIndex: 'status', render: statusTag }, { title: '训练运行', dataIndex: 'training_run_id' },
];

function Equipment({ classId }: { classId: string }) {
  const [search, setSearch] = useSearchParams();
  const from = search.get('date_from') || '';
  const to = search.get('date_to') || '';
  const device = search.get('equipment_id') || '';
  const isUsage = search.get('mode') === 'usage';
  const page = Math.min(1000000, Math.max(1, Number.parseInt(search.get('page') || '1', 10) || 1));
  const key = query({ class_id: classId, date_from: from, date_to: to, equipment_id: device });
  const load = useCallback(async () => {
    const filters = { class_id: classId, date_from: from, date_to: to, equipment_id: device };
    const [equipment, trend, choices] = await Promise.all([
      management.equipment(filters), management.trends(filters),
      device ? management.equipment({ ...filters, equipment_id: '' }) : Promise.resolve(null),
    ]);
    return { equipment, trend, devices: (choices || equipment).equipment.map(row => row.equipment_id).filter(Boolean) };
  }, [classId, from, to, device]);
  const loadPage = useCallback(async () => {
    const filters = { class_id: classId, date_from: from, date_to: to, equipment_id: device,
      limit: String(pageSize), offset: String((page - 1) * pageSize) };
    return isUsage
      ? { kind: 'usage' as const, ...(await management.usage(filters)) }
      : { kind: 'bookings' as const, ...(await management.bookings(filters)) };
  }, [classId, from, to, device, page, isUsage]);
  function update(values: Record<string, string | undefined>) {
    const next = new URLSearchParams(search);
    Object.entries(values).forEach(([name, value]) => value ? next.set(name, value) : next.delete(name));
    setSearch(next);
  }
  return <>
    <Form className="manage-filters" layout="inline" key={key} initialValues={{ date_from: from, date_to: to }}
      onFinish={values => update({ ...values, page: undefined })}>
      <Form.Item name="date_from" label="开始日期"><Input type="date" /></Form.Item>
      <Form.Item name="date_to" label="结束日期" dependencies={['date_from']} rules={[({ getFieldValue }) => ({
        validator: (_, value) => !value || !getFieldValue('date_from') || value >= getFieldValue('date_from')
          ? Promise.resolve() : Promise.reject(new Error('结束日期应晚于或等于开始日期')),
      })]}><Input type="date" /></Form.Item>
      <Button htmlType="submit" type="primary">应用日期</Button>
      <Button onClick={() => update({ date_from: undefined, date_to: undefined, equipment_id: undefined, page: undefined })}>清除筛选</Button>
    </Form>
    <Data resourceKey={key} load={load}>{({ equipment, trend, devices }) => <>
      <ScopeNotice scope={equipment.scope} />
      <div className="manage-strip">
        <span>预约 <strong>{equipment.totals.bookings}</strong></span><span>实际用机 <strong>{equipment.totals.usage}</strong></span>
        <span>预约上机 <strong>{equipment.totals.usage_booking_start}</strong></span><span>手工开放 <strong>{equipment.totals.usage_manual_open_lab}</strong></span>
        <label>设备或场地 <Select aria-label="设备或场地" allowClear placeholder="全部" value={device || undefined}
          options={[...new Set([...devices, ...(device ? [device] : [])])].map(value => ({ value }))}
          onChange={value => update({ equipment_id: value, page: undefined })} /></label>
      </div>
      <Trends days={trend.days} />
      <Alert showIcon type="info" message={'设备利用率暂不可计算，缺少' + equipment.utilization.missing} />
    </>}</Data>
    <Card title={<h2>设备明细</h2>}>
      <Tabs activeKey={isUsage ? 'usage' : 'bookings'} onChange={mode => update({ mode, page: undefined })}
        items={[{ key: 'bookings', label: '预约记录' }, { key: 'usage', label: '用机记录' }]} />
      <Data resourceKey={key + page + isUsage} load={loadPage}>{data => {
        const pagination = { current: page, pageSize, total: data.total, showSizeChanger: false,
          showTotal: (total: number) => `共 ${total} 条`, onChange: (value: number) => update({ page: String(value) }) };
        return data.kind === 'usage' ? <Table rowKey="usage_id" dataSource={data.items} columns={usageColumns} scroll={{ x: 1050 }} pagination={pagination} />
          : <Table rowKey="booking_id" dataSource={data.items} columns={bookingColumns} scroll={{ x: 900 }} pagination={pagination} />;
      }}</Data>
    </Card>
  </>;
}

function Tasks({ classId }: { classId: string }) {
  const load = useCallback(() => management.tasks({ class_id: classId }), [classId]);
  return <Data resourceKey={classId} load={load}>{data => <>
    <ScopeNotice scope={data.scope} />
    <Card title={<h2>范围内完成率 · {formatRate(data.metrics[0].rate)}</h2>}>
      <p className="manage-muted">{data.metrics[0].rule}</p>
      <Table rowKey="class_id" dataSource={data.classes} pagination={false} scroll={{ x: 560 }} columns={[
        { title: '班级', dataIndex: 'class_id' }, { title: '已提交配对', dataIndex: 'numerator_submitted' },
        { title: '应提交配对', dataIndex: 'denominator_pairs' }, { title: '完成率', dataIndex: 'rate_submitted', render: formatRate },
      ]} expandable={{ expandedRowRender: row => <Table rowKey="task_version_id" dataSource={row.tasks} size="small" columns={[
        { title: '任务', dataIndex: 'title' }, { title: '任务版本', dataIndex: 'task_version_id', render: auditLink },
        { title: '已提交', dataIndex: 'numerator_submitted' }, { title: '应参与学生', dataIndex: 'denominator_students' },
        { title: '完成率', dataIndex: 'rate_submitted', render: formatRate },
      ]} pagination={{ pageSize: 10 }} /> }} />
    </Card>
  </>}</Data>;
}

function Incidents({ classId }: { classId: string }) {
  const load = useCallback(async () => {
    const [data, practiceQueue] = await Promise.all([
      management.incidents({ class_id: classId }), practice.queue().catch(() => null),
    ]);
    const details = new Map(practiceQueue?.reports.map(report => [report.id, report]));
    const tickets = [...data.repair_tickets.items].sort(pendingFirst);
    const reports = data.anomaly_reports.items.map(report => {
      const detail = details.get(report.report_id);
      return { ...report, status: detail ? reportStatus(detail) : report.status, workstation: detail?.escalation_context?.workstation };
    }).sort(pendingFirst);
    const facts = [
      ...tickets.map(ticket => ({ status: ticket.status, classId: ticket.class_id, resource: ticket.equipment_id })),
      ...reports.map(report => ({ status: report.status, classId: report.class_id, resource: report.workstation })),
    ];
    const stations = await readStationDirectory(facts.filter(fact => fact.resource).map(fact => fact.classId));
    return { data, tickets, reports, facts, stations, verificationAvailable: practiceQueue !== null };
  }, [classId]);
  const common = [{ title: '班级', dataIndex: 'class_id' }, { title: '状态', dataIndex: 'status', render: statusTag },
    { title: '描述', dataIndex: 'description' }, { title: '登记时间', dataIndex: 'created_at', render: dateTime }];
  return <Data resourceKey={classId} load={load}>{({ data, tickets, reports, facts, stations, verificationAvailable }) => <>
    <ScopeNotice scope={data.scope} />
    <section className="manage-andon" aria-labelledby="manage-andon-heading">
      <h2 id="manage-andon-heading">安灯优先级队列</h2>
      <IncidentKpis facts={facts} stations={stations} verificationAvailable={verificationAvailable} />
      <Card title={<h2>设备报修 · {data.repair_tickets.count}</h2>}>
        {tickets.length ? <Table rowKey="ticket_id" size="small" dataSource={tickets} scroll={{ x: 770 }} columns={[
          { title: '工单编号', dataIndex: 'ticket_id', render: auditLink }, { title: '设备', dataIndex: 'equipment_id' }, ...common,
        ]} /> : <p className="incident-empty">暂无设备报修</p>}
      </Card>
      <Card title={<h2>异常上报 · {data.anomaly_reports.count}</h2>}>
        {reports.length ? <Table rowKey="report_id" size="small" dataSource={reports} scroll={{ x: 820 }} columns={[
          { title: '上报编号', dataIndex: 'report_id', render: auditLink }, { title: '分类', dataIndex: 'category' }, ...common,
        ]} /> : <p className="incident-empty">暂无异常上报</p>}
      </Card>
    </section>
  </>}</Data>;
}
const questions = ['预约几笔、实际使用几次？', '任务完成率是多少？', '报修和异常各几条？'];
const drillRoutes = {
  bookings: ['预约明细', 'equipment', 'bookings'],
  usage: ['用机明细', 'equipment', 'usage'],
  tasks: ['任务明细', 'tasks', ''],
  tickets: ['工单明细', 'incidents', ''],
} as const;

function Ask() {
  const [question, setQuestion] = useState('');
  const [answer, setAnswer] = useState<Answer>();
  const [working, setWorking] = useState(false);
  const [error, setError] = useState('');
  async function ask(value: string) {
    setWorking(true);
    setAnswer(undefined);
    setError('');
    try { setAnswer(await management.ask(value)); }
    catch (failure) { setError(errorText(failure)); }
    finally { setWorking(false); }
  }
  return <Card className="manage-ask">
    <Form onFinish={() => { void ask(question.trim()); }}>
      <Form.Item label="问题" htmlFor="ops-question">
        <Input.TextArea id="ops-question" rows={3} value={question} maxLength={500} disabled={working}
          onChange={event => setQuestion(event.target.value)} placeholder="例如，C1-SYN 这个班预约几笔、实际使用几次？" />
      </Form.Item>
      <Button type="primary" htmlType="submit" loading={working} disabled={!question.trim()}>查询</Button>
    </Form>
    <Space wrap>
      {questions.map(value => <Button key={value} disabled={working} onClick={() => { setQuestion(value); void ask(value); }}>{value}</Button>)}
    </Space>
    {error && <Alert showIcon type="error" message={error} />}
    {answer && <section aria-live="polite">
      <h2>{answer.kind === 'answered' ? '查询结果' : answer.kind === 'clarify' ? '请补充查询条件' : '请求已拒绝'}</h2>
      <p className="manage-answer">{answer.answer}</p>
      <Space wrap>{answer.blocks.flatMap((block, i) => Object.keys(drillRoutes).flatMap(key => {
        const entry = drillRoutes[key as keyof typeof drillRoutes];
        if (!block.drill[key]) return [];
        const [label, path, mode] = entry;
        const filters = answer.parsed?.filters || {};
        return [<Link key={i + key} to={'/manage/' + path + query({
          class_id: filters.class_id, date_from: filters.date_from, date_to: filters.date_to, mode,
        })}>{label} <ArrowRightOutlined /></Link>];
      }))}</Space>
    </section>}
  </Card>;
}

function Access() {
  const [generation, setGeneration] = useState(0);
  const [target, setTarget] = useState<{ action: 'grant' | 'revoke'; class_id: string; course_code: string }>();
  const [working, setWorking] = useState(false);
  const [error, setError] = useState('');
  const [receipt, setReceipt] = useState<{ grant_id: string; reason: string }>();
  const grantField = (title: string, dataIndex: string, width?: number) => ({
    title, dataIndex, width, onCell: () => ({ className: 'grant-field', 'data-label': title }),
  });
  const grantColumns = [
    grantField('班级', 'class_id', 110), grantField('资料课程', 'course_code', 124),
    { ...grantField('生效时间', 'granted_at', 188), render: dateTime }, grantField('授权编号', 'grant_id'),
  ];
  async function confirm() {
    if (!target) return;
    setWorking(true);
    setError('');
    try {
      const data = await management.changeGrant(target.action, target.class_id, target.course_code);
      setReceipt(data.outcome);
      setTarget(undefined);
      setGeneration(value => value + 1);
    } catch (failure) { setError(errorText(failure)); }
    finally { setWorking(false); }
  }
  return <>
    {receipt && <Alert showIcon type="success" message={
      <Space>{({ created: '授权已生效', removed: '授权已撤销', duplicate: '该授权已存在', not_found: '该授权已不存在' })[receipt.reason] || '操作已处理'}
        {receipt.grant_id && auditLink(receipt.grant_id)}</Space>
    } />}
    <Data resourceKey={String(generation)} load={management.grants}>{data => <>
      <ScopeNotice scope={data.scope} />
      <Card title={<h2>班级课程资料授权</h2>}>
        <Form layout="inline" className="manage-filters" onFinish={values => {
          setError('');
          setTarget({ action: 'grant', class_id: values.class_id, course_code: values.course_code });
        }}>
          <Form.Item name="class_id" label="授权班级" rules={[{ required: true }]}>
            <Select aria-label="授权班级" placeholder="选择班级" options={data.scope.class_ids.map(value => ({ value }))} />
          </Form.Item>
          <Form.Item name="course_code" label="资料课程" rules={[{ required: true }]}>
            <Select aria-label="资料课程" placeholder="选择资料课程" options={data.course_codes.map(value => ({ value }))} />
          </Form.Item>
          <Button type="primary" htmlType="submit">新增授权</Button>
        </Form>
        <Table<Grant> className="grant-register" rowKey="grant_id" dataSource={data.courses} scroll={{ x: 760 }} columns={[...grantColumns, {
          title: '操作', render: (_, row) => <Button danger size="small" onClick={() => {
            setError('');
            setTarget({ action: 'revoke', class_id: row.class_id, course_code: row.course_code });
          }}>撤销</Button>,
        }]} />
      </Card>
      <Card title={<h2>已有单份资料授权</h2>}>
        <Table className="grant-register" rowKey="grant_id" dataSource={data.materials} scroll={{ x: 760 }} columns={[
          ...grantColumns, grantField('资料编号', 'doc_id'),
        ]} />
      </Card>
    </>}</Data>
    <Modal title={target?.action === 'revoke' ? '确认撤销授权' : '确认新增授权'} open={!!target}
      okText="确认操作" cancelText="取消" confirmLoading={working}
      onCancel={() => { if (!working) setTarget(undefined); }} onOk={confirm}>
      {target && <p>{target.action === 'revoke' ? '撤销' : '授予'}班级 <strong>{target.class_id}</strong> 的 <strong>{target.course_code}</strong> 课程资料访问权。</p>}
      {error && <Alert showIcon type="error" message={error} />}
    </Modal>
  </>;
}

const auditActions: Record<string, string> = {
  CREATE_BOOKING_PENDING: '提交预约', APPROVE_BOOKING: '批准预约', REJECT_BOOKING: '驳回预约',
  START_TRAINING: '开始用机', FINISH_TRAINING: '结束用机', RELEASE_EQUIPMENT: '释放设备',
  OPEN_REPAIR_TICKET: '登记报修', CLOSE_REPAIR_TICKET: '关闭报修',
  STUDENT_REPORTED_ANOMALY: '学生上报异常', TEACHER_VERIFY_ANOMALY: '教师核验异常',
  'management.grant_course': '授予课程资料访问权', 'management.revoke_course': '撤销课程资料访问权',
};

const auditColumns = [
  { title: '时间', dataIndex: 'created_at', render: dateTime }, { title: '业务编号', dataIndex: 'record_id' },
  { title: '动作', dataIndex: 'action', render: (value: string) => <Tag title={value}>{auditActions[value] || value}</Tag> },
  { title: '操作编号', dataIndex: 'operation_id' }, { title: '操作人摘要', dataIndex: 'actor_hash' },
];

function Audit() {
  const [search, setSearch] = useSearchParams();
  const id = search.get('record_id') || '';
  const load = useCallback(() => management.audit(id), [id]);
  return <>
    <Card><Form key={id} layout="inline" className="manage-filters" initialValues={{ record_id: id }}
      onFinish={values => setSearch({ record_id: values.record_id.trim() })}>
      <Form.Item name="record_id" label="业务编号" rules={[{ required: true, pattern: /^[A-Za-z0-9_-]{1,64}$/, message: '请输入有效的业务编号' }]}>
        <Input minLength={1} maxLength={64} placeholder="例如，预约编号 BK-…" />
      </Form.Item>
      <Button htmlType="submit" type="primary">查找记录</Button>
    </Form></Card>
    {id && <Card title={<h2>{id} 的操作记录</h2>}>
      <Data resourceKey={id} load={load}>{data => <Table<AuditEvent> rowKey={event => event.source + event.event_id}
        dataSource={data.items} columns={auditColumns} scroll={{ x: 860 }}
        locale={{ emptyText: '当前范围内没有这条业务记录的审计事件' }} />}</Data>
    </Card>}
  </>;
}

export default function ManagementWorkspace() {
  const { section = '' } = useParams();
  const [search, setSearch] = useSearchParams();
  if (!Object.prototype.hasOwnProperty.call(managementNav, section)) return <Result status="404" title="找不到管理页面" />;
  const title = managementNav[section as keyof typeof managementNav];
  const classId = search.get('class_id') || '';
  const pages = { '': Overview, equipment: Equipment, tasks: Tasks, incidents: Incidents, ask: Ask, access: Access, audit: Audit };
  const Page = pages[section as keyof typeof pages];
  return <div className={section === 'incidents' ? 'manage-workspace manage-incidents' : 'manage-workspace'}>
    <header className="manage-heading"><h1>{title}</h1>
      {['', 'equipment', 'tasks', 'incidents'].includes(section) &&
        <Data resourceKey="class-options" load={loadClasses}>{data => <Select aria-label="班级范围"
          className="manage-class-picker" value={classId} options={[{ value: '', label: '本租户全部班级' },
            ...[...new Set([...data.scope.class_ids, ...(classId ? [classId] : [])])].map(value => ({ value, label: value }))]}
          onChange={value => {
            const next = new URLSearchParams(search);
            if (value) next.set('class_id', value); else next.delete('class_id');
            next.delete('equipment_id');
            next.delete('page');
            setSearch(next);
          }} />}</Data>}
    </header>
    <Page key={section} classId={classId} />
  </div>;
}

const loadClasses = () => management.summary({});
