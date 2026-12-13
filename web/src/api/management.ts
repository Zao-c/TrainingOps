import { request } from './client';

export interface Scope { class_ids: string[]; partial: boolean }
export interface Metric { numerator: number; denominator: number | null; rate: number | null; rule: string; source_table: string }
export interface Day { date: string; bookings: number; usage: number }
interface Task { task_version_id: string; title: string; numerator_submitted: number; denominator_students: number; rate_submitted: number | null }
export interface ClassTasks { class_id: string; numerator_submitted: number; denominator_pairs: number; rate_submitted: number | null; tasks: Task[] }
export interface Booking { booking_id: string; class_id: string; equipment_id: string; booking_date: string; time_slot: string; status: string; training_run_id: string }
export interface Usage { usage_id: string; class_id: string; equipment_id: string; started_at: string; source: string; status: string; booking_id: string; training_run_id: string }
export interface Ticket { ticket_id: string; equipment_id: string; class_id: string; status: string; description: string; created_at: string }
export interface Report { report_id: string; class_id: string; status: string; category: string; severity: string; description: string; created_at: string }
interface Page<T> { items: T[]; total: number }
interface Summary {
  scope: Scope;
  cards: [
    { primary: number; secondary: { bookings: number }; utilization: { rate: number | null; missing: string } },
    { primary: number; secondary: { denominator: number; rate: number | null } },
    { primary: number; secondary: { repair_tickets: number; anomaly_reports: number } },
  ];
}
export interface Grant { grant_id: string; class_id: string; course_code: string; granted_at: string; doc_id?: string }
export interface AuditEvent { source: string; event_id: number; record_id: string; operation_id: string; actor_hash: string; action: string; created_at: string }
export interface Answer {
  kind: 'answered' | 'clarify' | 'refused' | 'refuse';
  answer: string;
  parsed?: { filters: Record<string, string> };
  blocks: { metrics: Metric[]; drill: Record<string, string> }[];
}
type Params = Record<string, string>;

export function query(params: Params) {
  const search = new URLSearchParams(Object.entries(params).filter(([, value]) => value));
  return search.size ? '?' + search.toString() : '';
}

const ops = '/api/teacher/ops/';
export const management = {
  summary: (params: Params) => request<Summary>(ops + 'summary' + query(params)),
  trends: (params: Params) => request<{ scope: Scope; days: Day[] }>(ops + 'trends' + query(params)),
  equipment: (params: Params) => request<{
    scope: Scope;
    totals: { bookings: number; usage: number; usage_booking_start: number; usage_manual_open_lab: number };
    utilization: { rate: number | null; missing: string };
    equipment: { equipment_id: string; bookings: number; usage: number }[];
  }>(ops + 'equipment' + query(params)),
  bookings: (params: Params) => request<Page<Booking>>(ops + 'equipment/bookings' + query(params)),
  usage: (params: Params) => request<Page<Usage>>(ops + 'equipment/usage' + query(params)),
  tasks: (params: Params) => request<{ scope: Scope; metrics: Metric[]; classes: ClassTasks[] }>(ops + 'tasks' + query(params)),
  incidents: (params: Params) => request<{
    scope: Scope;
    repair_tickets: { items: Ticket[]; count: number };
    anomaly_reports: { items: Report[]; count: number };
  }>(ops + 'tickets' + query(params)),
  ask: (question: string) => request<Answer>(ops + 'ask', { question }),
  grants: () => request<{ scope: Scope; course_codes: string[]; courses: Grant[]; materials: Grant[] }>('/api/admin/grants'),
  changeGrant: (action: 'grant' | 'revoke', class_id: string, course_code: string) =>
    request<{ outcome: { grant_id: string; reason: string } }>('/api/admin/grants', { action, class_id, course_code, confirmed: true }),
  audit: (record_id: string) => request<{ items: AuditEvent[] }>('/api/admin/audit' + query({ record_id })),
};
