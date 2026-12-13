import { request, type EscalationContext } from './client';

export type Task = {
  task_version_id: string; title: string; goal: string; course_code: string; class_id: string; class_key: string;
  claim_status: string; steps: { step_no: number; title: string; detail: string }[];
};
export type Progress = { claim_status: string; percent: number; completed_steps: number; current_step: number;
  events: { step_no: number; event: string; note: string }[] };
export type Booking = { class_key: string; booking_id: string; status: string; equipment_id: string; time_slot: string;
  purpose: string; start_min: number; end_min: number; task_version_id: string };
export type Report = {
  class_id: string; id: string; kind: string; status: string; summary: string;
  feedback?: { verdict: string; comment?: string };
  escalation_context?: EscalationContext | null;
};
export type BookingForm = { resource_id: string; date: string; start: string; end: string; task_version_id: string; purpose: string };
export type Receipt = { result: { record_id: string; status: string; created: boolean } };
export type Preview = { proposal: { preview_text: string; normalized_description: string }; signature: string; writes: number };
const student = '/api/student';
const teacher = '/api/teacher/practice';
const taskURL = (id: string) => student + '/tasks/' + encodeURIComponent(id);

export const practice = {
  tasks: () => request<{ tasks: Task[] }>(student + '/tasks'),
  progress: (id: string) => request<Progress>(taskURL(id) + '/progress'),
  taskAction: (id: string, action: string, payload: object) => request<unknown>(taskURL(id) + '/' + action, payload),
  bookings: () => request<{ bookings: Booking[] }>(student + '/bookings'),
  equipment: () => request<{ equipment: { id: string; name: string; status: string; class_id: string; class_key: string }[] }>(student + '/bookings/equipment'),
  availability: (form: BookingForm) => request<{ available: boolean; reason: string }>(
    student + '/bookings/availability?' + new URLSearchParams({ resource_id: form.resource_id, date: form.date, start: form.start, end: form.end })),
  book: (form: BookingForm, operation_id: string) => request<Receipt>(student + '/bookings', { ...form, operation_id }),
  bookingAction: (id: string, action: string) => request<Receipt>(
    student + '/bookings/' + encodeURIComponent(id) + '/' + action, {}),
  reports: () => request<{ reports: Report[] }>(student + '/reports'),
  preview: (data: object) => request<Preview>(student + '/reports/preview', data),
  confirm: (preview: Preview) => request<Receipt>(student + '/reports/confirm', preview),
  queue: () => request<{ bookings: Booking[]; reports: Report[] }>(teacher),
  approve: (booking_id: string, decision: 'approved' | 'rejected') => request<Receipt>(teacher + '/approve', { booking_id, decision }),
  verify: (id: string, verdict: string) => request<Receipt>(teacher + '/verify', { id, verdict, operation_id: crypto.randomUUID() }),
};
