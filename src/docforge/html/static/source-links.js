/* Source links for the multi-file reader. The single-page inspector does not load this file. */
(function (host) {
  "use strict";
  host.DocForgeSourceLinks=function(box,node){
    for(const link of node.links || []){
      let url;
      try {url=new URL(link.url);} catch {continue;}
      if(url.protocol!=="https:" || url.username || url.password)continue;
      const a=document.createElement("a");
      a.textContent=String(link.label);a.className="df-source-link";
      a.href=url.href;a.title=url.href;a.rel="noopener noreferrer";a.target="_blank";a.referrerPolicy="no-referrer";
      box.appendChild(a);
    }
  };
})(window);
