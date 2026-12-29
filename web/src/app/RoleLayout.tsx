import { useState, useEffect } from 'react';
import { Alert, Button } from 'antd';
import {
  AppstoreOutlined, CalendarOutlined, CommentOutlined, ControlOutlined, HomeOutlined,
  FileTextOutlined, FormOutlined, LogoutOutlined, ReadOutlined, UserOutlined, ToolOutlined,
} from '@ant-design/icons';
import { NavLink, Outlet, useLocation } from 'react-router-dom';
import { teacherNav } from '../features/teacher/nav';

import { managementNav } from '../features/management/nav';

export function Brand() {
  return <span className="brand"><span className="brand-mark"><ControlOutlined /></span>
    <span><strong>TrainingOps</strong><small>工业实训学习平台</small></span></span>;
}

export function RoleLayout({ signOut, teacher = false, admin = false }: { signOut: () => Promise<void>; teacher?: boolean; admin?: boolean }) {
  const { pathname } = useLocation();
  const [expanded, setExpanded] = useState(false);
  useEffect(() => { setExpanded(false); }, [pathname]);
  const managing = admin && pathname.startsWith('/manage');
  const [failed, setFailed] = useState(false);
  const [working, setWorking] = useState(false);
  async function logout() {
    setWorking(true);
    setFailed(false);
    try { await signOut(); } catch { setFailed(true); } finally { setWorking(false); }
  }
  return <div className={teacher || admin ? "workspace staff-shell" : "workspace student-shell"}>
    <a className="skip-link" href="#main-content">跳到主要内容</a>
    <aside onClick={event=>{if((event.target as Element).closest('a')) setExpanded(false)}} id="course-nav" className={'sidebar'+(expanded?' menu-open':'')} onKeyDown={e=>{
      if(e.key==='Escape' && expanded){setExpanded(false);document.getElementById('menu-switch')?.focus();}
    }}>
      <button type="button" id="menu-switch" aria-expanded={expanded}
        onClick={()=>setExpanded(!expanded)}>{expanded?'收起菜单':'全部菜单'} {expanded?'−':'+'}</button>
      <NavLink to={managing ? "/manage" : teacher ? "/teach" : "/learn"} className="brand-link"><Brand /></NavLink>
      {managing ? <nav className="teacher-nav" aria-label="管理导航">
        {Object.entries(managementNav).map(([key, label]) => <NavLink end={!key} key={key}
          to={key ? '/manage/' + key : '/manage'}>{label}</NavLink>)}
      </nav> : teacher ? <nav className="teacher-nav" aria-label="教学导航">
        {Object.entries(teacherNav).map(([key, label]) => <NavLink end={!key} key={key}
          to={key ? '/teach/' + key : '/teach'}>{label}</NavLink>)}
      </nav> : <nav aria-label="学习导航">
        <NavLink end to="/learn"><HomeOutlined aria-hidden={true} />学习首页</NavLink>
        <NavLink to="/learn/courses"><ReadOutlined aria-hidden={true} />我的课程</NavLink>
        <NavLink to="/learn/assistant"><CommentOutlined aria-hidden={true} />课程助教</NavLink>
        <NavLink to="/learn/tasks"><FileTextOutlined aria-hidden={true} />实训任务</NavLink>
        <NavLink to="/learn/troubleshoot"><ToolOutlined aria-hidden={true} />手册排障</NavLink>
        <NavLink to="/learn/bookings"><CalendarOutlined aria-hidden={true} />设备预约</NavLink>
        <NavLink to="/learn/reports"><FormOutlined aria-hidden={true} />实训上报</NavLink>
      </nav>}
    </aside>
    <div className="stage">
      <header className="topbar">
        <span><AppstoreOutlined /> {managing ? "管理工作台" : teacher ? "教学工作台" : "学生学习中心"}</span>
        {teacher && <nav className="staff-links" aria-label="常用工作">
          {managing ? <><NavLink to="/manage/equipment">设备运营</NavLink><NavLink to="/manage/audit">操作审计</NavLink></>
            : <><NavLink to="/teach/reviews">成果审核</NavLink><NavLink to="/teach/incidents">异常工单</NavLink></>}
        </nav>}
        <div className="session">{admin && <NavLink to={managing ? "/teach" : "/manage"}>
          {managing ? "教学工作台" : "管理工作台"}</NavLink>}<span><UserOutlined /> {admin ? "管理员" : teacher ? "教师" : "学生"}</span>
          <Button type="text" icon={<LogoutOutlined />} loading={working} onClick={logout}>退出登录</Button>
        </div>
      </header>
      {failed && <Alert type="error" showIcon message="退出失败，请重试。" />}
      <main id="main-content" className="content"><Outlet /></main>
    </div>
  </div>;
}
