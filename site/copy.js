// 给代码块加「复制」按钮；没有 JS 或剪贴板权限时页面照常可读
for (const box of document.querySelectorAll('.code')) {
  if (!navigator.clipboard) break;
  const button = document.createElement('button');
  button.type = 'button';
  button.textContent = '复制命令';
  button.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(box.querySelector('code').textContent);
      button.textContent = '已复制';
    } catch {
      button.textContent = '复制失败，请手动选择';
    }
    setTimeout(() => { button.textContent = '复制命令'; }, 2000);
  });
  box.prepend(button);
}
