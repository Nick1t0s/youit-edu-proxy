function o(n){if(!n)return"-";const e=new Date(n),t=new Date;let g=t.getFullYear()-e.getFullYear();const a=t.getMonth()-e.getMonth();return(a<0||a===0&&t.getDate()<e.getDate())&&g--,g}export{o as g};
