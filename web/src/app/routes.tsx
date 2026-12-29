import {Workcell} from '../features/learning/Workcell';
import { lazy, Suspense, useCallback, useEffect, useState } from 'react';
import { Alert, Button, Form, Input, Result, Spin } from 'antd';
import { LockOutlined, UserOutlined } from '@ant-design/icons';
import { Navigate, Route, Routes, useLocation } from 'react-router-dom';
import { api, ApiError, type Identity } from '../api/client';
import { Brand, RoleLayout } from './RoleLayout';
import { Home } from '../features/learning/Home';
import { CourseList } from '../features/learning/CourseList';
import { Loading } from '../features/learning/components';
import { CourseDetail } from '../features/learning/CourseDetail';

const TaskList = lazy(() => import('../features/student/PracticePages').then(module => ({ default: module.TaskList })));
const TaskDetail = lazy(() => import('../features/student/PracticePages').then(module => ({ default: module.TaskDetail })));
const Bookings = lazy(() => import('../features/student/PracticePages').then(module => ({ default: module.Bookings })));
const Reports = lazy(() => import('../features/student/PracticePages').then(module => ({ default: module.Reports })));
const TeacherApprovals = lazy(() => import('../features/student/PracticePages').then(module => ({ default: module.TeacherApprovals })));
const ManagementWorkspace = lazy(() => import('../features/management/Workspace'));
const TeacherWorkspace = lazy(() => import('../features/teacher/Workspace'));
const AssistantPage = lazy(() => import('../features/assistant/AssistantPage'));
const Troubleshoot = lazy(() => import('../features/student/Troubleshoot'));
const Classroom = lazy(() => import('../features/learning/Classroom'));
const noSession = (error: unknown) => error instanceof ApiError && [401, 403].includes(error.status);

export function AppRoutes() {
  const [identity, setIdentity] = useState<Identity | null>();
  const [failed, setFailed] = useState(false);
  const location = useLocation();


  const refresh = useCallback(async () => {
    setFailed(false);
    try { setIdentity((await api.me()).identity); }
    catch (error) {
      if (noSession(error)) setIdentity(null);
      else setFailed(true);
    }
  }, []);
  useEffect(() => { void refresh(); }, [refresh]);

  async function signOut() { await api.logout(); setIdentity(null); }

  if (failed) return <Result status="error" title="暂时无法检查登录状态"
    extra={<Button onClick={refresh}>重试</Button>} />;
  if (identity === undefined) return <div className="route-status"><Spin size="large" /></div>;
  const teacher = identity?.role === 'teacher' || identity?.role === 'admin';
  const admin = identity?.role === 'admin';
  const home = admin ? '/manage' : teacher ? '/teach' : '/learn';
  const requested: unknown = location.state?.from;
  const permitted = admin ? /^\/(?:manage|teach)(?:[/?]|$)/ : teacher ? /^\/teach(?:[/?]|$)/ : /^\/learn(?:[/?]|$)/;
  const afterLogin = typeof requested === 'string' && permitted.test(requested) ? requested : home;
  if (identity && identity.role !== 'student' && !teacher) return <Result status="403" title="此入口供学生使用"
    extra={<Button onClick={() => { void signOut().catch(() => setFailed(true)); }}>退出登录</Button>} />;

  return <Routes>
    <Route path="/login" element={identity ? <Navigate to={afterLogin} replace /> :
      <Login onLogin={setIdentity} />} />
    <Route element={identity ? <RoleLayout signOut={signOut} teacher={teacher} admin={admin} /> :
      <Navigate to="/login" replace state={{ from: location.pathname + location.search }} />}>
      <Route path="/" element={<Navigate to={home} replace />} />
      <Route path="/manage/:section?" element={admin ? <Suspense fallback={<Loading />}><ManagementWorkspace /></Suspense>
        : <Result status="403" title="此入口供管理员使用" />} />
      <Route path="/teach/:section?/:classId?" element={teacher ? <Suspense fallback={<Loading />}><TeacherWorkspace recheckSession={refresh} /></Suspense>
        : <Result status="403" title="此入口供教师使用" />} />
      <Route path="/teach/approvals" element={teacher ? <Suspense fallback={<Loading />}><TeacherApprovals recheckSession={refresh} /></Suspense>
        : <Result status="403" title="此入口供教师使用" />} />
      {teacher ? <Route path="/learn/*" element={<Navigate to="/teach" replace />} /> : <>
      <Route path="/learn/troubleshoot" element={<Suspense fallback={<Loading />}><Troubleshoot identity={identity!} /></Suspense>} />
      <Route path="/learn/tasks" element={<Suspense fallback={<Loading />}><TaskList recheckSession={refresh} /></Suspense>} />
      <Route path="/learn/tasks/:taskVersionId" element={<Suspense fallback={<Loading />}><TaskDetail recheckSession={refresh} /></Suspense>} />
      <Route path="/learn/bookings" element={<Suspense fallback={<Loading />}><Bookings recheckSession={refresh} /></Suspense>} />
      <Route path="/learn/reports" element={<Suspense fallback={<Loading />}><Reports recheckSession={refresh} /></Suspense>} />
      <Route path="/learn" element={<Home recheckSession={refresh} />} />
      <Route path="/learn/assistant" element={<Suspense fallback={<Loading />}><AssistantPage recheckSession={refresh} /></Suspense>} />
      <Route path="/learn/courses" element={<CourseList recheckSession={refresh} />} />
      <Route path="/learn/courses/:projectId/lessons/:lessonId" element={<Suspense fallback={<Loading />}><Classroom recheckSession={refresh} /></Suspense>} />
      <Route path="/learn/courses/:projectId" element={<CourseDetail recheckSession={refresh} />} />
      </>}
    </Route>
    <Route path="*" element={<Result status="404" title="找不到页面" />} />
  </Routes>;
}

function Login({ onLogin }: { onLogin: (identity: Identity) => void }) {
  const [error, setError] = useState('');
  const [working, setWorking] = useState(false);

  async function submit(values: { username: string; password: string }) {
    setWorking(true);
    setError('');
    try {
      await api.login(values);
      const { identity } = await api.me();
      onLogin(identity);

    } catch (failure) {
      if (noSession(failure)) setError('无法登录，请检查账号和密码。');
      else if (failure instanceof ApiError && failure.status === 429) setError('登录尝试过多，请稍后重试。');
      else setError('暂时无法登录，请稍后重试。');
    } finally { setWorking(false); }
  }

  return <main className="login-screen">
    <div className="login-image"><Brand /><Workcell/><div className="welcome"><p>工业机器人<br />实训中心</p>
      <span>课程学习　 /　 设备预约　 /　 现场排障</span></div></div>
    <div className="login-body">
      <section className="login-form">
        <h1>登录 TrainingOps</h1>
        <p>使用学校分配的账号登录。</p>
        {error && <Alert type="error" showIcon message={error} />}
        <Form layout="vertical" onFinish={submit} requiredMark={false} size="large">
          <Form.Item name="username" label="账号" rules={[{ required: true, message: '请输入账号' }]}>
            <Input autoComplete="username" placeholder="学校分配的账号" prefix={<UserOutlined />} />
          </Form.Item>
          <Form.Item name="password" label="密码" rules={[{ required: true, message: '请输入密码' }]}>
            <Input.Password autoComplete="current-password" placeholder="请输入密码" prefix={<LockOutlined />} />
          </Form.Item>
          <Button htmlType="submit" type="primary" block loading={working}>登录</Button>
        </Form>
      </section>
    </div>
  </main>;
}
