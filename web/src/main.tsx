import { createRoot } from 'react-dom/client';
import { ConfigProvider } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import { createBrowserRouter, RouterProvider } from 'react-router-dom';
import { AppRoutes } from './app/routes';
import './styles.css';
import './courseware.css';
import './assistant.css';
import './practice.css';
import './campus.css';
import './studio.css';
import './secondary.css';

const router = createBrowserRouter([{ path: '*', element: <AppRoutes /> }], { basename: '/app' });

createRoot(document.getElementById('root')!).render(
  <ConfigProvider locale={zhCN} button={{ autoInsertSpace: false }} theme={{ token: {
    colorPrimary: '#0F766E', colorText: '#202c27', colorTextSecondary: '#53645c',
    colorBgBase: '#fffefa', colorBorder: '#dedfd5', colorInfo: '#0F766E',
    colorSuccess: '#0F766E', colorWarning: '#D97706', colorError: '#984531',
    borderRadius: 9, fontFamily: 'Inter, "Microsoft YaHei", "PingFang SC", sans-serif',
  }, components: {
    Table: { headerBg: '#f0f1ea', rowHoverBg: '#f5f7ef' },
    Drawer: { colorBgElevated: '#FAF9F6' },
  } }}>
    <RouterProvider router={router} />
  </ConfigProvider>,
);
