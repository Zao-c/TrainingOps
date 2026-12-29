import { Workcell } from './Workcell';
import { ArrowRightOutlined, CalendarOutlined, ReadOutlined, ToolOutlined, FormOutlined, FileTextOutlined } from '@ant-design/icons';
import { useState } from 'react';
import { Link } from 'react-router-dom';
import { api } from '../../api/client';
import { useResource } from '../../app/useResource';
import { classroomPath, coursePath, lessonPath, Loading, ReadError } from './components';

export function Home({ recheckSession }: { recheckSession: () => Promise<void> }) {
  const [onlyOpen,setOnlyOpen] = useState(false);
  const { result, retry } = useResource('home', api.home);
  if (!result) return <Loading />;
  if ('error' in result) return <ReadError error={result.error} retry={retry} recheckSession={recheckSession} />;
  const { courses, class_ids, progress, resume } = result.data;
  const continueTo = resume?.kind === 'courseware'
    ? classroomPath(resume.project_id, resume.lesson_id)
    : resume ? lessonPath(resume.project_id, resume.lesson_id) : '/learn/courses';
  const remaining = courses.filter(c => c.progress.submitted < c.progress.total);
  return <div className="study-desk">
    <header><h1 id="home-title">我的学习</h1><span>{class_ids.join('、')}</span></header>
    {resume && <section className="resume-line"><Workcell/>
      <div><small>上次学习　{resume.course_title}</small>
        <h2>{resume.lesson_title}{resume.page ? ' · 第 ' + resume.page + ' 页' : ''}</h2></div>
      <Link to={continueTo}>继续学习 <ArrowRightOutlined /></Link>
    </section>}
    <div className="desk-columns">
      <section aria-labelledby="my-courses">
        <h2 id="my-courses"><ReadOutlined /> 我的课程</h2>
        <div className="course-filter">
          <button aria-pressed={!onlyOpen} onClick={()=>setOnlyOpen(false)}>全部 {courses.length}</button>
          <button aria-pressed={onlyOpen} onClick={()=>setOnlyOpen(true)}>有未交课次 {remaining.length}</button>
        </div>
        {(onlyOpen ? remaining : courses).map((c,index)=>
          <Link className="study-row" key={c.project_id} to={coursePath(c.project_id)}>
            <span className="course-number">{String(index+1).padStart(2,'0')}</span>
            <div><small>{c.course_code}</small><h3>{c.title}</h3></div>
            {c.progress.total ? <div className="lesson-steps"><span>已提交 {c.progress.submitted} / {c.progress.total}</span>
              <progress aria-label={c.title+' 提交进度'} value={c.progress.submitted} max={c.progress.total}/></div> : <small>暂无已发布课次</small>}
            <ArrowRightOutlined />
          </Link>)}
        {(!courses.length || (onlyOpen && !remaining.length)) && <p role="status">{courses.length?'已发布课次均已提交。':'当前没有可学习的课程。'}</p>}
      </section>
      <nav aria-label="实训快捷操作"><h2>实训</h2>
        <Link to="/learn/tasks"><FileTextOutlined />查看任务<span>{progress.claimed} 进行中</span></Link>
        <Link to="/learn/bookings"><CalendarOutlined />预约设备</Link>
        <Link to="/learn/troubleshoot"><ToolOutlined />排查故障</Link>
        <Link to="/learn/reports"><FormOutlined />上报异常</Link>
      </nav>
    </div>
  </div>;
}
