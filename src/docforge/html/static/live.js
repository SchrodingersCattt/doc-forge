(() => {
  const start=Number(new URL(document.currentScript.src).searchParams.get("v"));
  const notice=document.createElement("div");
  notice.setAttribute("role","status");
  notice.style.cssText="background:#fff1d6;color:#743708;padding:8px;text-align:center";
  function warn(text){notice.textContent=text;document.body.prepend(notice);}
  async function check(){
    try {
      const [version,failed]=await (await fetch("/_revision",{cache:"no-store"})).json();
      if (version!==start){location.reload();return;}
      if(failed)warn("Rebuild failed · showing the last successful version");else notice.remove();
    } catch {warn("Local preview disconnected");}
    setTimeout(check,1500);
  }
  check();
})();
