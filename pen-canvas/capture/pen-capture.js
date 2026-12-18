"use strict";(()=>{var Sn=Object.create;var Ze=Object.defineProperty;var En=Object.getOwnPropertyDescriptor;var _n=Object.getOwnPropertyNames;var Cn=Object.getPrototypeOf,Tn=Object.prototype.hasOwnProperty;var An=(e,t,n)=>()=>{if(n)throw n[0];try{return e&&(t=e(e=0)),t}catch(r){throw n=[r],r}};var he=(e,t)=>()=>{try{return t||e((t={exports:{}}).exports,t),t.exports}catch(n){throw t=0,n}};var In=(e,t,n,r)=>{if(t&&typeof t=="object"||typeof t=="function")for(let i of _n(t))!Tn.call(e,i)&&i!==n&&Ze(e,i,{get:()=>t[i],enumerable:!(r=En(t,i))||r.enumerable});return e};var Je=(e,t,n)=>(n=e!=null?Sn(Cn(e)):{},In(t||!e||!e.__esModule?Ze(n,"default",{value:e,enumerable:!0}):n,e));var tt=he(de=>{"use strict";L();de.byteLength=Rn;de.toByteArray=Un;de.fromByteArray=Pn;var $=[],M=[],Bn=typeof Uint8Array<"u"?Uint8Array:Array,Ce="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";for(Z=0,Qe=Ce.length;Z<Qe;++Z)$[Z]=Ce[Z],M[Ce.charCodeAt(Z)]=Z;var Z,Qe;M[45]=62;M[95]=63;function et(e){var t=e.length;if(t%4>0)throw new Error("Invalid string. Length must be a multiple of 4");var n=e.indexOf("=");n===-1&&(n=t);var r=n===t?0:4-n%4;return[n,r]}function Rn(e){var t=et(e),n=t[0],r=t[1];return(n+r)*3/4-r}function Fn(e,t,n){return(t+n)*3/4-n}function Un(e){var t,n=et(e),r=n[0],i=n[1],o=new Bn(Fn(e,r,i)),s=0,a=i>0?r-4:r,l;for(l=0;l<a;l+=4)t=M[e.charCodeAt(l)]<<18|M[e.charCodeAt(l+1)]<<12|M[e.charCodeAt(l+2)]<<6|M[e.charCodeAt(l+3)],o[s++]=t>>16&255,o[s++]=t>>8&255,o[s++]=t&255;return i===2&&(t=M[e.charCodeAt(l)]<<2|M[e.charCodeAt(l+1)]>>4,o[s++]=t&255),i===1&&(t=M[e.charCodeAt(l)]<<10|M[e.charCodeAt(l+1)]<<4|M[e.charCodeAt(l+2)]>>2,o[s++]=t>>8&255,o[s++]=t&255),o}function Ln(e){return $[e>>18&63]+$[e>>12&63]+$[e>>6&63]+$[e&63]}function Nn(e,t,n){for(var r,i=[],o=t;o<n;o+=3)r=(e[o]<<16&16711680)+(e[o+1]<<8&65280)+(e[o+2]&255),i.push(Ln(r));return i.join("")}function Pn(e){for(var t,n=e.length,r=n%3,i=[],o=16383,s=0,a=n-r;s<a;s+=o)i.push(Nn(e,s,s+o>a?a:s+o));return r===1?(t=e[n-1],i.push($[t>>2]+$[t<<4&63]+"==")):r===2&&(t=(e[n-2]<<8)+e[n-1],i.push($[t>>10]+$[t>>4&63]+$[t<<2&63]+"=")),i.join("")}});var nt=he(Te=>{L();Te.read=function(e,t,n,r,i){var o,s,a=i*8-r-1,l=(1<<a)-1,c=l>>1,u=-7,h=n?i-1:0,y=n?-1:1,g=e[t+h];for(h+=y,o=g&(1<<-u)-1,g>>=-u,u+=a;u>0;o=o*256+e[t+h],h+=y,u-=8);for(s=o&(1<<-u)-1,o>>=-u,u+=r;u>0;s=s*256+e[t+h],h+=y,u-=8);if(o===0)o=1-c;else{if(o===l)return s?NaN:(g?-1:1)*(1/0);s=s+Math.pow(2,r),o=o-c}return(g?-1:1)*s*Math.pow(2,o-r)};Te.write=function(e,t,n,r,i,o){var s,a,l,c=o*8-i-1,u=(1<<c)-1,h=u>>1,y=i===23?Math.pow(2,-24)-Math.pow(2,-77):0,g=r?0:o-1,f=r?1:-1,p=t<0||t===0&&1/t<0?1:0;for(t=Math.abs(t),isNaN(t)||t===1/0?(a=isNaN(t)?1:0,s=u):(s=Math.floor(Math.log(t)/Math.LN2),t*(l=Math.pow(2,-s))<1&&(s--,l*=2),s+h>=1?t+=y/l:t+=y*Math.pow(2,1-h),t*l>=2&&(s++,l/=2),s+h>=u?(a=0,s=u):s+h>=1?(a=(t*l-1)*Math.pow(2,i),s=s+h):(a=t*Math.pow(2,h-1)*Math.pow(2,i),s=0));i>=8;e[n+g]=a&255,g+=f,a/=256,i-=8);for(s=s<<i|a,c+=i;c>0;e[n+g]=s&255,g+=f,s/=256,c-=8);e[n+g-f]|=p*128}});var bt=he(ie=>{"use strict";L();var Ae=tt(),ne=nt(),rt=typeof Symbol=="function"&&typeof Symbol.for=="function"?Symbol.for("nodejs.util.inspect.custom"):null;ie.Buffer=d;ie.SlowBuffer=jn;ie.INSPECT_MAX_BYTES=50;var fe=2147483647;ie.kMaxLength=fe;d.TYPED_ARRAY_SUPPORT=Mn();!d.TYPED_ARRAY_SUPPORT&&typeof console<"u"&&typeof console.error=="function"&&console.error("This browser lacks typed array (Uint8Array) support which is required by `buffer` v5.x. Use `buffer` v4.x if you require old browser support.");function Mn(){try{let e=new Uint8Array(1),t={foo:function(){return 42}};return Object.setPrototypeOf(t,Uint8Array.prototype),Object.setPrototypeOf(e,t),e.foo()===42}catch{return!1}}Object.defineProperty(d.prototype,"parent",{enumerable:!0,get:function(){if(d.isBuffer(this))return this.buffer}});Object.defineProperty(d.prototype,"offset",{enumerable:!0,get:function(){if(d.isBuffer(this))return this.byteOffset}});function Y(e){if(e>fe)throw new RangeError('The value "'+e+'" is invalid for option "size"');let t=new Uint8Array(e);return Object.setPrototypeOf(t,d.prototype),t}function d(e,t,n){if(typeof e=="number"){if(typeof t=="string")throw new TypeError('The "string" argument must be of type string. Received type number');return Fe(e)}return at(e,t,n)}d.poolSize=8192;function at(e,t,n){if(typeof e=="string")return Dn(e,t);if(ArrayBuffer.isView(e))return $n(e);if(e==null)throw new TypeError("The first argument must be one of type string, Buffer, ArrayBuffer, Array, or Array-like Object. Received type "+typeof e);if(z(e,ArrayBuffer)||e&&z(e.buffer,ArrayBuffer)||typeof SharedArrayBuffer<"u"&&(z(e,SharedArrayBuffer)||e&&z(e.buffer,SharedArrayBuffer)))return Be(e,t,n);if(typeof e=="number")throw new TypeError('The "value" argument must not be of type number. Received type number');let r=e.valueOf&&e.valueOf();if(r!=null&&r!==e)return d.from(r,t,n);let i=zn(e);if(i)return i;if(typeof Symbol<"u"&&Symbol.toPrimitive!=null&&typeof e[Symbol.toPrimitive]=="function")return d.from(e[Symbol.toPrimitive]("string"),t,n);throw new TypeError("The first argument must be one of type string, Buffer, ArrayBuffer, Array, or Array-like Object. Received type "+typeof e)}d.from=function(e,t,n){return at(e,t,n)};Object.setPrototypeOf(d.prototype,Uint8Array.prototype);Object.setPrototypeOf(d,Uint8Array);function lt(e){if(typeof e!="number")throw new TypeError('"size" argument must be of type number');if(e<0)throw new RangeError('The value "'+e+'" is invalid for option "size"')}function On(e,t,n){return lt(e),e<=0?Y(e):t!==void 0?typeof n=="string"?Y(e).fill(t,n):Y(e).fill(t):Y(e)}d.alloc=function(e,t,n){return On(e,t,n)};function Fe(e){return lt(e),Y(e<0?0:Ue(e)|0)}d.allocUnsafe=function(e){return Fe(e)};d.allocUnsafeSlow=function(e){return Fe(e)};function Dn(e,t){if((typeof t!="string"||t==="")&&(t="utf8"),!d.isEncoding(t))throw new TypeError("Unknown encoding: "+t);let n=ct(e,t)|0,r=Y(n),i=r.write(e,t);return i!==n&&(r=r.slice(0,i)),r}function Ie(e){let t=e.length<0?0:Ue(e.length)|0,n=Y(t);for(let r=0;r<t;r+=1)n[r]=e[r]&255;return n}function $n(e){if(z(e,Uint8Array)){let t=new Uint8Array(e);return Be(t.buffer,t.byteOffset,t.byteLength)}return Ie(e)}function Be(e,t,n){if(t<0||e.byteLength<t)throw new RangeError('"offset" is outside of buffer bounds');if(e.byteLength<t+(n||0))throw new RangeError('"length" is outside of buffer bounds');let r;return t===void 0&&n===void 0?r=new Uint8Array(e):n===void 0?r=new Uint8Array(e,t):r=new Uint8Array(e,t,n),Object.setPrototypeOf(r,d.prototype),r}function zn(e){if(d.isBuffer(e)){let t=Ue(e.length)|0,n=Y(t);return n.length===0||e.copy(n,0,0,t),n}if(e.length!==void 0)return typeof e.length!="number"||Ne(e.length)?Y(0):Ie(e);if(e.type==="Buffer"&&Array.isArray(e.data))return Ie(e.data)}function Ue(e){if(e>=fe)throw new RangeError("Attempt to allocate Buffer larger than maximum size: 0x"+fe.toString(16)+" bytes");return e|0}function jn(e){return+e!=e&&(e=0),d.alloc(+e)}d.isBuffer=function(t){return t!=null&&t._isBuffer===!0&&t!==d.prototype};d.compare=function(t,n){if(z(t,Uint8Array)&&(t=d.from(t,t.offset,t.byteLength)),z(n,Uint8Array)&&(n=d.from(n,n.offset,n.byteLength)),!d.isBuffer(t)||!d.isBuffer(n))throw new TypeError('The "buf1", "buf2" arguments must be one of type Buffer or Uint8Array');if(t===n)return 0;let r=t.length,i=n.length;for(let o=0,s=Math.min(r,i);o<s;++o)if(t[o]!==n[o]){r=t[o],i=n[o];break}return r<i?-1:i<r?1:0};d.isEncoding=function(t){switch(String(t).toLowerCase()){case"hex":case"utf8":case"utf-8":case"ascii":case"latin1":case"binary":case"base64":case"ucs2":case"ucs-2":case"utf16le":case"utf-16le":return!0;default:return!1}};d.concat=function(t,n){if(!Array.isArray(t))throw new TypeError('"list" argument must be an Array of Buffers');if(t.length===0)return d.alloc(0);let r;if(n===void 0)for(n=0,r=0;r<t.length;++r)n+=t[r].length;let i=d.allocUnsafe(n),o=0;for(r=0;r<t.length;++r){let s=t[r];if(z(s,Uint8Array))o+s.length>i.length?(d.isBuffer(s)||(s=d.from(s)),s.copy(i,o)):Uint8Array.prototype.set.call(i,s,o);else if(d.isBuffer(s))s.copy(i,o);else throw new TypeError('"list" argument must be an Array of Buffers');o+=s.length}return i};function ct(e,t){if(d.isBuffer(e))return e.length;if(ArrayBuffer.isView(e)||z(e,ArrayBuffer))return e.byteLength;if(typeof e!="string")throw new TypeError('The "string" argument must be one of type string, Buffer, or ArrayBuffer. Received type '+typeof e);let n=e.length,r=arguments.length>2&&arguments[2]===!0;if(!r&&n===0)return 0;let i=!1;for(;;)switch(t){case"ascii":case"latin1":case"binary":return n;case"utf8":case"utf-8":return Re(e).length;case"ucs2":case"ucs-2":case"utf16le":case"utf-16le":return n*2;case"hex":return n>>>1;case"base64":return wt(e).length;default:if(i)return r?-1:Re(e).length;t=(""+t).toLowerCase(),i=!0}}d.byteLength=ct;function Wn(e,t,n){let r=!1;if((t===void 0||t<0)&&(t=0),t>this.length||((n===void 0||n>this.length)&&(n=this.length),n<=0)||(n>>>=0,t>>>=0,n<=t))return"";for(e||(e="utf8");;)switch(e){case"hex":return Qn(this,t,n);case"utf8":case"utf-8":return ht(this,t,n);case"ascii":return Zn(this,t,n);case"latin1":case"binary":return Jn(this,t,n);case"base64":return Gn(this,t,n);case"ucs2":case"ucs-2":case"utf16le":case"utf-16le":return er(this,t,n);default:if(r)throw new TypeError("Unknown encoding: "+e);e=(e+"").toLowerCase(),r=!0}}d.prototype._isBuffer=!0;function J(e,t,n){let r=e[t];e[t]=e[n],e[n]=r}d.prototype.swap16=function(){let t=this.length;if(t%2!==0)throw new RangeError("Buffer size must be a multiple of 16-bits");for(let n=0;n<t;n+=2)J(this,n,n+1);return this};d.prototype.swap32=function(){let t=this.length;if(t%4!==0)throw new RangeError("Buffer size must be a multiple of 32-bits");for(let n=0;n<t;n+=4)J(this,n,n+3),J(this,n+1,n+2);return this};d.prototype.swap64=function(){let t=this.length;if(t%8!==0)throw new RangeError("Buffer size must be a multiple of 64-bits");for(let n=0;n<t;n+=8)J(this,n,n+7),J(this,n+1,n+6),J(this,n+2,n+5),J(this,n+3,n+4);return this};d.prototype.toString=function(){let t=this.length;return t===0?"":arguments.length===0?ht(this,0,t):Wn.apply(this,arguments)};d.prototype.toLocaleString=d.prototype.toString;d.prototype.equals=function(t){if(!d.isBuffer(t))throw new TypeError("Argument must be a Buffer");return this===t?!0:d.compare(this,t)===0};d.prototype.inspect=function(){let t="",n=ie.INSPECT_MAX_BYTES;return t=this.toString("hex",0,n).replace(/(.{2})/g,"$1 ").trim(),this.length>n&&(t+=" ... "),"<Buffer "+t+">"};rt&&(d.prototype[rt]=d.prototype.inspect);d.prototype.compare=function(t,n,r,i,o){if(z(t,Uint8Array)&&(t=d.from(t,t.offset,t.byteLength)),!d.isBuffer(t))throw new TypeError('The "target" argument must be one of type Buffer or Uint8Array. Received type '+typeof t);if(n===void 0&&(n=0),r===void 0&&(r=t?t.length:0),i===void 0&&(i=0),o===void 0&&(o=this.length),n<0||r>t.length||i<0||o>this.length)throw new RangeError("out of range index");if(i>=o&&n>=r)return 0;if(i>=o)return-1;if(n>=r)return 1;if(n>>>=0,r>>>=0,i>>>=0,o>>>=0,this===t)return 0;let s=o-i,a=r-n,l=Math.min(s,a),c=this.slice(i,o),u=t.slice(n,r);for(let h=0;h<l;++h)if(c[h]!==u[h]){s=c[h],a=u[h];break}return s<a?-1:a<s?1:0};function ut(e,t,n,r,i){if(e.length===0)return-1;if(typeof n=="string"?(r=n,n=0):n>2147483647?n=2147483647:n<-2147483648&&(n=-2147483648),n=+n,Ne(n)&&(n=i?0:e.length-1),n<0&&(n=e.length+n),n>=e.length){if(i)return-1;n=e.length-1}else if(n<0)if(i)n=0;else return-1;if(typeof t=="string"&&(t=d.from(t,r)),d.isBuffer(t))return t.length===0?-1:it(e,t,n,r,i);if(typeof t=="number")return t=t&255,typeof Uint8Array.prototype.indexOf=="function"?i?Uint8Array.prototype.indexOf.call(e,t,n):Uint8Array.prototype.lastIndexOf.call(e,t,n):it(e,[t],n,r,i);throw new TypeError("val must be string, number or Buffer")}function it(e,t,n,r,i){let o=1,s=e.length,a=t.length;if(r!==void 0&&(r=String(r).toLowerCase(),r==="ucs2"||r==="ucs-2"||r==="utf16le"||r==="utf-16le")){if(e.length<2||t.length<2)return-1;o=2,s/=2,a/=2,n/=2}function l(u,h){return o===1?u[h]:u.readUInt16BE(h*o)}let c;if(i){let u=-1;for(c=n;c<s;c++)if(l(e,c)===l(t,u===-1?0:c-u)){if(u===-1&&(u=c),c-u+1===a)return u*o}else u!==-1&&(c-=c-u),u=-1}else for(n+a>s&&(n=s-a),c=n;c>=0;c--){let u=!0;for(let h=0;h<a;h++)if(l(e,c+h)!==l(t,h)){u=!1;break}if(u)return c}return-1}d.prototype.includes=function(t,n,r){return this.indexOf(t,n,r)!==-1};d.prototype.indexOf=function(t,n,r){return ut(this,t,n,r,!0)};d.prototype.lastIndexOf=function(t,n,r){return ut(this,t,n,r,!1)};function qn(e,t,n,r){n=Number(n)||0;let i=e.length-n;r?(r=Number(r),r>i&&(r=i)):r=i;let o=t.length;r>o/2&&(r=o/2);let s;for(s=0;s<r;++s){let a=parseInt(t.substr(s*2,2),16);if(Ne(a))return s;e[n+s]=a}return s}function Yn(e,t,n,r){return pe(Re(t,e.length-n),e,n,r)}function Hn(e,t,n,r){return pe(ir(t),e,n,r)}function Xn(e,t,n,r){return pe(wt(t),e,n,r)}function Vn(e,t,n,r){return pe(or(t,e.length-n),e,n,r)}d.prototype.write=function(t,n,r,i){if(n===void 0)i="utf8",r=this.length,n=0;else if(r===void 0&&typeof n=="string")i=n,r=this.length,n=0;else if(isFinite(n))n=n>>>0,isFinite(r)?(r=r>>>0,i===void 0&&(i="utf8")):(i=r,r=void 0);else throw new Error("Buffer.write(string, encoding, offset[, length]) is no longer supported");let o=this.length-n;if((r===void 0||r>o)&&(r=o),t.length>0&&(r<0||n<0)||n>this.length)throw new RangeError("Attempt to write outside buffer bounds");i||(i="utf8");let s=!1;for(;;)switch(i){case"hex":return qn(this,t,n,r);case"utf8":case"utf-8":return Yn(this,t,n,r);case"ascii":case"latin1":case"binary":return Hn(this,t,n,r);case"base64":return Xn(this,t,n,r);case"ucs2":case"ucs-2":case"utf16le":case"utf-16le":return Vn(this,t,n,r);default:if(s)throw new TypeError("Unknown encoding: "+i);i=(""+i).toLowerCase(),s=!0}};d.prototype.toJSON=function(){return{type:"Buffer",data:Array.prototype.slice.call(this._arr||this,0)}};function Gn(e,t,n){return t===0&&n===e.length?Ae.fromByteArray(e):Ae.fromByteArray(e.slice(t,n))}function ht(e,t,n){n=Math.min(e.length,n);let r=[],i=t;for(;i<n;){let o=e[i],s=null,a=o>239?4:o>223?3:o>191?2:1;if(i+a<=n){let l,c,u,h;switch(a){case 1:o<128&&(s=o);break;case 2:l=e[i+1],(l&192)===128&&(h=(o&31)<<6|l&63,h>127&&(s=h));break;case 3:l=e[i+1],c=e[i+2],(l&192)===128&&(c&192)===128&&(h=(o&15)<<12|(l&63)<<6|c&63,h>2047&&(h<55296||h>57343)&&(s=h));break;case 4:l=e[i+1],c=e[i+2],u=e[i+3],(l&192)===128&&(c&192)===128&&(u&192)===128&&(h=(o&15)<<18|(l&63)<<12|(c&63)<<6|u&63,h>65535&&h<1114112&&(s=h))}}s===null?(s=65533,a=1):s>65535&&(s-=65536,r.push(s>>>10&1023|55296),s=56320|s&1023),r.push(s),i+=a}return Kn(r)}var ot=4096;function Kn(e){let t=e.length;if(t<=ot)return String.fromCharCode.apply(String,e);let n="",r=0;for(;r<t;)n+=String.fromCharCode.apply(String,e.slice(r,r+=ot));return n}function Zn(e,t,n){let r="";n=Math.min(e.length,n);for(let i=t;i<n;++i)r+=String.fromCharCode(e[i]&127);return r}function Jn(e,t,n){let r="";n=Math.min(e.length,n);for(let i=t;i<n;++i)r+=String.fromCharCode(e[i]);return r}function Qn(e,t,n){let r=e.length;(!t||t<0)&&(t=0),(!n||n<0||n>r)&&(n=r);let i="";for(let o=t;o<n;++o)i+=sr[e[o]];return i}function er(e,t,n){let r=e.slice(t,n),i="";for(let o=0;o<r.length-1;o+=2)i+=String.fromCharCode(r[o]+r[o+1]*256);return i}d.prototype.slice=function(t,n){let r=this.length;t=~~t,n=n===void 0?r:~~n,t<0?(t+=r,t<0&&(t=0)):t>r&&(t=r),n<0?(n+=r,n<0&&(n=0)):n>r&&(n=r),n<t&&(n=t);let i=this.subarray(t,n);return Object.setPrototypeOf(i,d.prototype),i};function R(e,t,n){if(e%1!==0||e<0)throw new RangeError("offset is not uint");if(e+t>n)throw new RangeError("Trying to access beyond buffer length")}d.prototype.readUintLE=d.prototype.readUIntLE=function(t,n,r){t=t>>>0,n=n>>>0,r||R(t,n,this.length);let i=this[t],o=1,s=0;for(;++s<n&&(o*=256);)i+=this[t+s]*o;return i};d.prototype.readUintBE=d.prototype.readUIntBE=function(t,n,r){t=t>>>0,n=n>>>0,r||R(t,n,this.length);let i=this[t+--n],o=1;for(;n>0&&(o*=256);)i+=this[t+--n]*o;return i};d.prototype.readUint8=d.prototype.readUInt8=function(t,n){return t=t>>>0,n||R(t,1,this.length),this[t]};d.prototype.readUint16LE=d.prototype.readUInt16LE=function(t,n){return t=t>>>0,n||R(t,2,this.length),this[t]|this[t+1]<<8};d.prototype.readUint16BE=d.prototype.readUInt16BE=function(t,n){return t=t>>>0,n||R(t,2,this.length),this[t]<<8|this[t+1]};d.prototype.readUint32LE=d.prototype.readUInt32LE=function(t,n){return t=t>>>0,n||R(t,4,this.length),(this[t]|this[t+1]<<8|this[t+2]<<16)+this[t+3]*16777216};d.prototype.readUint32BE=d.prototype.readUInt32BE=function(t,n){return t=t>>>0,n||R(t,4,this.length),this[t]*16777216+(this[t+1]<<16|this[t+2]<<8|this[t+3])};d.prototype.readBigUInt64LE=X(function(t){t=t>>>0,re(t,"offset");let n=this[t],r=this[t+7];(n===void 0||r===void 0)&&le(t,this.length-8);let i=n+this[++t]*2**8+this[++t]*2**16+this[++t]*2**24,o=this[++t]+this[++t]*2**8+this[++t]*2**16+r*2**24;return BigInt(i)+(BigInt(o)<<BigInt(32))});d.prototype.readBigUInt64BE=X(function(t){t=t>>>0,re(t,"offset");let n=this[t],r=this[t+7];(n===void 0||r===void 0)&&le(t,this.length-8);let i=n*2**24+this[++t]*2**16+this[++t]*2**8+this[++t],o=this[++t]*2**24+this[++t]*2**16+this[++t]*2**8+r;return(BigInt(i)<<BigInt(32))+BigInt(o)});d.prototype.readIntLE=function(t,n,r){t=t>>>0,n=n>>>0,r||R(t,n,this.length);let i=this[t],o=1,s=0;for(;++s<n&&(o*=256);)i+=this[t+s]*o;return o*=128,i>=o&&(i-=Math.pow(2,8*n)),i};d.prototype.readIntBE=function(t,n,r){t=t>>>0,n=n>>>0,r||R(t,n,this.length);let i=n,o=1,s=this[t+--i];for(;i>0&&(o*=256);)s+=this[t+--i]*o;return o*=128,s>=o&&(s-=Math.pow(2,8*n)),s};d.prototype.readInt8=function(t,n){return t=t>>>0,n||R(t,1,this.length),this[t]&128?(255-this[t]+1)*-1:this[t]};d.prototype.readInt16LE=function(t,n){t=t>>>0,n||R(t,2,this.length);let r=this[t]|this[t+1]<<8;return r&32768?r|4294901760:r};d.prototype.readInt16BE=function(t,n){t=t>>>0,n||R(t,2,this.length);let r=this[t+1]|this[t]<<8;return r&32768?r|4294901760:r};d.prototype.readInt32LE=function(t,n){return t=t>>>0,n||R(t,4,this.length),this[t]|this[t+1]<<8|this[t+2]<<16|this[t+3]<<24};d.prototype.readInt32BE=function(t,n){return t=t>>>0,n||R(t,4,this.length),this[t]<<24|this[t+1]<<16|this[t+2]<<8|this[t+3]};d.prototype.readBigInt64LE=X(function(t){t=t>>>0,re(t,"offset");let n=this[t],r=this[t+7];(n===void 0||r===void 0)&&le(t,this.length-8);let i=this[t+4]+this[t+5]*2**8+this[t+6]*2**16+(r<<24);return(BigInt(i)<<BigInt(32))+BigInt(n+this[++t]*2**8+this[++t]*2**16+this[++t]*2**24)});d.prototype.readBigInt64BE=X(function(t){t=t>>>0,re(t,"offset");let n=this[t],r=this[t+7];(n===void 0||r===void 0)&&le(t,this.length-8);let i=(n<<24)+this[++t]*2**16+this[++t]*2**8+this[++t];return(BigInt(i)<<BigInt(32))+BigInt(this[++t]*2**24+this[++t]*2**16+this[++t]*2**8+r)});d.prototype.readFloatLE=function(t,n){return t=t>>>0,n||R(t,4,this.length),ne.read(this,t,!0,23,4)};d.prototype.readFloatBE=function(t,n){return t=t>>>0,n||R(t,4,this.length),ne.read(this,t,!1,23,4)};d.prototype.readDoubleLE=function(t,n){return t=t>>>0,n||R(t,8,this.length),ne.read(this,t,!0,52,8)};d.prototype.readDoubleBE=function(t,n){return t=t>>>0,n||R(t,8,this.length),ne.read(this,t,!1,52,8)};function U(e,t,n,r,i,o){if(!d.isBuffer(e))throw new TypeError('"buffer" argument must be a Buffer instance');if(t>i||t<o)throw new RangeError('"value" argument is out of bounds');if(n+r>e.length)throw new RangeError("Index out of range")}d.prototype.writeUintLE=d.prototype.writeUIntLE=function(t,n,r,i){if(t=+t,n=n>>>0,r=r>>>0,!i){let a=Math.pow(2,8*r)-1;U(this,t,n,r,a,0)}let o=1,s=0;for(this[n]=t&255;++s<r&&(o*=256);)this[n+s]=t/o&255;return n+r};d.prototype.writeUintBE=d.prototype.writeUIntBE=function(t,n,r,i){if(t=+t,n=n>>>0,r=r>>>0,!i){let a=Math.pow(2,8*r)-1;U(this,t,n,r,a,0)}let o=r-1,s=1;for(this[n+o]=t&255;--o>=0&&(s*=256);)this[n+o]=t/s&255;return n+r};d.prototype.writeUint8=d.prototype.writeUInt8=function(t,n,r){return t=+t,n=n>>>0,r||U(this,t,n,1,255,0),this[n]=t&255,n+1};d.prototype.writeUint16LE=d.prototype.writeUInt16LE=function(t,n,r){return t=+t,n=n>>>0,r||U(this,t,n,2,65535,0),this[n]=t&255,this[n+1]=t>>>8,n+2};d.prototype.writeUint16BE=d.prototype.writeUInt16BE=function(t,n,r){return t=+t,n=n>>>0,r||U(this,t,n,2,65535,0),this[n]=t>>>8,this[n+1]=t&255,n+2};d.prototype.writeUint32LE=d.prototype.writeUInt32LE=function(t,n,r){return t=+t,n=n>>>0,r||U(this,t,n,4,4294967295,0),this[n+3]=t>>>24,this[n+2]=t>>>16,this[n+1]=t>>>8,this[n]=t&255,n+4};d.prototype.writeUint32BE=d.prototype.writeUInt32BE=function(t,n,r){return t=+t,n=n>>>0,r||U(this,t,n,4,4294967295,0),this[n]=t>>>24,this[n+1]=t>>>16,this[n+2]=t>>>8,this[n+3]=t&255,n+4};function dt(e,t,n,r,i){yt(t,r,i,e,n,7);let o=Number(t&BigInt(4294967295));e[n++]=o,o=o>>8,e[n++]=o,o=o>>8,e[n++]=o,o=o>>8,e[n++]=o;let s=Number(t>>BigInt(32)&BigInt(4294967295));return e[n++]=s,s=s>>8,e[n++]=s,s=s>>8,e[n++]=s,s=s>>8,e[n++]=s,n}function ft(e,t,n,r,i){yt(t,r,i,e,n,7);let o=Number(t&BigInt(4294967295));e[n+7]=o,o=o>>8,e[n+6]=o,o=o>>8,e[n+5]=o,o=o>>8,e[n+4]=o;let s=Number(t>>BigInt(32)&BigInt(4294967295));return e[n+3]=s,s=s>>8,e[n+2]=s,s=s>>8,e[n+1]=s,s=s>>8,e[n]=s,n+8}d.prototype.writeBigUInt64LE=X(function(t,n=0){return dt(this,t,n,BigInt(0),BigInt("0xffffffffffffffff"))});d.prototype.writeBigUInt64BE=X(function(t,n=0){return ft(this,t,n,BigInt(0),BigInt("0xffffffffffffffff"))});d.prototype.writeIntLE=function(t,n,r,i){if(t=+t,n=n>>>0,!i){let l=Math.pow(2,8*r-1);U(this,t,n,r,l-1,-l)}let o=0,s=1,a=0;for(this[n]=t&255;++o<r&&(s*=256);)t<0&&a===0&&this[n+o-1]!==0&&(a=1),this[n+o]=(t/s>>0)-a&255;return n+r};d.prototype.writeIntBE=function(t,n,r,i){if(t=+t,n=n>>>0,!i){let l=Math.pow(2,8*r-1);U(this,t,n,r,l-1,-l)}let o=r-1,s=1,a=0;for(this[n+o]=t&255;--o>=0&&(s*=256);)t<0&&a===0&&this[n+o+1]!==0&&(a=1),this[n+o]=(t/s>>0)-a&255;return n+r};d.prototype.writeInt8=function(t,n,r){return t=+t,n=n>>>0,r||U(this,t,n,1,127,-128),t<0&&(t=255+t+1),this[n]=t&255,n+1};d.prototype.writeInt16LE=function(t,n,r){return t=+t,n=n>>>0,r||U(this,t,n,2,32767,-32768),this[n]=t&255,this[n+1]=t>>>8,n+2};d.prototype.writeInt16BE=function(t,n,r){return t=+t,n=n>>>0,r||U(this,t,n,2,32767,-32768),this[n]=t>>>8,this[n+1]=t&255,n+2};d.prototype.writeInt32LE=function(t,n,r){return t=+t,n=n>>>0,r||U(this,t,n,4,2147483647,-2147483648),this[n]=t&255,this[n+1]=t>>>8,this[n+2]=t>>>16,this[n+3]=t>>>24,n+4};d.prototype.writeInt32BE=function(t,n,r){return t=+t,n=n>>>0,r||U(this,t,n,4,2147483647,-2147483648),t<0&&(t=4294967295+t+1),this[n]=t>>>24,this[n+1]=t>>>16,this[n+2]=t>>>8,this[n+3]=t&255,n+4};d.prototype.writeBigInt64LE=X(function(t,n=0){return dt(this,t,n,-BigInt("0x8000000000000000"),BigInt("0x7fffffffffffffff"))});d.prototype.writeBigInt64BE=X(function(t,n=0){return ft(this,t,n,-BigInt("0x8000000000000000"),BigInt("0x7fffffffffffffff"))});function pt(e,t,n,r,i,o){if(n+r>e.length)throw new RangeError("Index out of range");if(n<0)throw new RangeError("Index out of range")}function mt(e,t,n,r,i){return t=+t,n=n>>>0,i||pt(e,t,n,4,34028234663852886e22,-34028234663852886e22),ne.write(e,t,n,r,23,4),n+4}d.prototype.writeFloatLE=function(t,n,r){return mt(this,t,n,!0,r)};d.prototype.writeFloatBE=function(t,n,r){return mt(this,t,n,!1,r)};function gt(e,t,n,r,i){return t=+t,n=n>>>0,i||pt(e,t,n,8,17976931348623157e292,-17976931348623157e292),ne.write(e,t,n,r,52,8),n+8}d.prototype.writeDoubleLE=function(t,n,r){return gt(this,t,n,!0,r)};d.prototype.writeDoubleBE=function(t,n,r){return gt(this,t,n,!1,r)};d.prototype.copy=function(t,n,r,i){if(!d.isBuffer(t))throw new TypeError("argument should be a Buffer");if(r||(r=0),!i&&i!==0&&(i=this.length),n>=t.length&&(n=t.length),n||(n=0),i>0&&i<r&&(i=r),i===r||t.length===0||this.length===0)return 0;if(n<0)throw new RangeError("targetStart out of bounds");if(r<0||r>=this.length)throw new RangeError("Index out of range");if(i<0)throw new RangeError("sourceEnd out of bounds");i>this.length&&(i=this.length),t.length-n<i-r&&(i=t.length-n+r);let o=i-r;return this===t&&typeof Uint8Array.prototype.copyWithin=="function"?this.copyWithin(n,r,i):Uint8Array.prototype.set.call(t,this.subarray(r,i),n),o};d.prototype.fill=function(t,n,r,i){if(typeof t=="string"){if(typeof n=="string"?(i=n,n=0,r=this.length):typeof r=="string"&&(i=r,r=this.length),i!==void 0&&typeof i!="string")throw new TypeError("encoding must be a string");if(typeof i=="string"&&!d.isEncoding(i))throw new TypeError("Unknown encoding: "+i);if(t.length===1){let s=t.charCodeAt(0);(i==="utf8"&&s<128||i==="latin1")&&(t=s)}}else typeof t=="number"?t=t&255:typeof t=="boolean"&&(t=Number(t));if(n<0||this.length<n||this.length<r)throw new RangeError("Out of range index");if(r<=n)return this;n=n>>>0,r=r===void 0?this.length:r>>>0,t||(t=0);let o;if(typeof t=="number")for(o=n;o<r;++o)this[o]=t;else{let s=d.isBuffer(t)?t:d.from(t,i),a=s.length;if(a===0)throw new TypeError('The value "'+t+'" is invalid for argument "value"');for(o=0;o<r-n;++o)this[o+n]=s[o%a]}return this};var te={};function Le(e,t,n){te[e]=class extends n{constructor(){super(),Object.defineProperty(this,"message",{value:t.apply(this,arguments),writable:!0,configurable:!0}),this.name=`${this.name} [${e}]`,this.stack,delete this.name}get code(){return e}set code(i){Object.defineProperty(this,"code",{configurable:!0,enumerable:!0,value:i,writable:!0})}toString(){return`${this.name} [${e}]: ${this.message}`}}}Le("ERR_BUFFER_OUT_OF_BOUNDS",function(e){return e?`${e} is outside of buffer bounds`:"Attempt to access memory outside buffer bounds"},RangeError);Le("ERR_INVALID_ARG_TYPE",function(e,t){return`The "${e}" argument must be of type number. Received type ${typeof t}`},TypeError);Le("ERR_OUT_OF_RANGE",function(e,t,n){let r=`The value of "${e}" is out of range.`,i=n;return Number.isInteger(n)&&Math.abs(n)>2**32?i=st(String(n)):typeof n=="bigint"&&(i=String(n),(n>BigInt(2)**BigInt(32)||n<-(BigInt(2)**BigInt(32)))&&(i=st(i)),i+="n"),r+=` It must be ${t}. Received ${i}`,r},RangeError);function st(e){let t="",n=e.length,r=e[0]==="-"?1:0;for(;n>=r+4;n-=3)t=`_${e.slice(n-3,n)}${t}`;return`${e.slice(0,n)}${t}`}function tr(e,t,n){re(t,"offset"),(e[t]===void 0||e[t+n]===void 0)&&le(t,e.length-(n+1))}function yt(e,t,n,r,i,o){if(e>n||e<t){let s=typeof t=="bigint"?"n":"",a;throw o>3?t===0||t===BigInt(0)?a=`>= 0${s} and < 2${s} ** ${(o+1)*8}${s}`:a=`>= -(2${s} ** ${(o+1)*8-1}${s}) and < 2 ** ${(o+1)*8-1}${s}`:a=`>= ${t}${s} and <= ${n}${s}`,new te.ERR_OUT_OF_RANGE("value",a,e)}tr(r,i,o)}function re(e,t){if(typeof e!="number")throw new te.ERR_INVALID_ARG_TYPE(t,"number",e)}function le(e,t,n){throw Math.floor(e)!==e?(re(e,n),new te.ERR_OUT_OF_RANGE(n||"offset","an integer",e)):t<0?new te.ERR_BUFFER_OUT_OF_BOUNDS:new te.ERR_OUT_OF_RANGE(n||"offset",`>= ${n?1:0} and <= ${t}`,e)}var nr=/[^+/0-9A-Za-z-_]/g;function rr(e){if(e=e.split("=")[0],e=e.trim().replace(nr,""),e.length<2)return"";for(;e.length%4!==0;)e=e+"=";return e}function Re(e,t){t=t||1/0;let n,r=e.length,i=null,o=[];for(let s=0;s<r;++s){if(n=e.charCodeAt(s),n>55295&&n<57344){if(!i){if(n>56319){(t-=3)>-1&&o.push(239,191,189);continue}else if(s+1===r){(t-=3)>-1&&o.push(239,191,189);continue}i=n;continue}if(n<56320){(t-=3)>-1&&o.push(239,191,189),i=n;continue}n=(i-55296<<10|n-56320)+65536}else i&&(t-=3)>-1&&o.push(239,191,189);if(i=null,n<128){if((t-=1)<0)break;o.push(n)}else if(n<2048){if((t-=2)<0)break;o.push(n>>6|192,n&63|128)}else if(n<65536){if((t-=3)<0)break;o.push(n>>12|224,n>>6&63|128,n&63|128)}else if(n<1114112){if((t-=4)<0)break;o.push(n>>18|240,n>>12&63|128,n>>6&63|128,n&63|128)}else throw new Error("Invalid code point")}return o}function ir(e){let t=[];for(let n=0;n<e.length;++n)t.push(e.charCodeAt(n)&255);return t}function or(e,t){let n,r,i,o=[];for(let s=0;s<e.length&&!((t-=2)<0);++s)n=e.charCodeAt(s),r=n>>8,i=n%256,o.push(i),o.push(r);return o}function wt(e){return Ae.toByteArray(rr(e))}function pe(e,t,n,r){let i;for(i=0;i<r&&!(i+n>=t.length||i>=e.length);++i)t[i+n]=e[i];return i}function z(e,t){return e instanceof t||e!=null&&e.constructor!=null&&e.constructor.name!=null&&e.constructor.name===t.name}function Ne(e){return e!==e}var sr=(function(){let e="0123456789abcdef",t=new Array(256);for(let n=0;n<16;++n){let r=n*16;for(let i=0;i<16;++i)t[r+i]=e[n]+e[i]}return t})();function X(e){return typeof BigInt>"u"?ar:e}function ar(){throw new Error("BigInt not supported")}});var N,L=An(()=>{"use strict";N=Je(bt(),1)});var Bt=he((ho,Pe)=>{"use strict";L();var oe=typeof Reflect=="object"?Reflect:null,vt=oe&&typeof oe.apply=="function"?oe.apply:function(t,n,r){return Function.prototype.apply.call(t,n,r)},me;oe&&typeof oe.ownKeys=="function"?me=oe.ownKeys:Object.getOwnPropertySymbols?me=function(t){return Object.getOwnPropertyNames(t).concat(Object.getOwnPropertySymbols(t))}:me=function(t){return Object.getOwnPropertyNames(t)};function lr(e){console&&console.warn&&console.warn(e)}var kt=Number.isNaN||function(t){return t!==t};function _(){_.init.call(this)}Pe.exports=_;Pe.exports.once=dr;_.EventEmitter=_;_.prototype._events=void 0;_.prototype._eventsCount=0;_.prototype._maxListeners=void 0;var xt=10;function ge(e){if(typeof e!="function")throw new TypeError('The "listener" argument must be of type Function. Received type '+typeof e)}Object.defineProperty(_,"defaultMaxListeners",{enumerable:!0,get:function(){return xt},set:function(e){if(typeof e!="number"||e<0||kt(e))throw new RangeError('The value of "defaultMaxListeners" is out of range. It must be a non-negative number. Received '+e+".");xt=e}});_.init=function(){(this._events===void 0||this._events===Object.getPrototypeOf(this)._events)&&(this._events=Object.create(null),this._eventsCount=0),this._maxListeners=this._maxListeners||void 0};_.prototype.setMaxListeners=function(t){if(typeof t!="number"||t<0||kt(t))throw new RangeError('The value of "n" is out of range. It must be a non-negative number. Received '+t+".");return this._maxListeners=t,this};function St(e){return e._maxListeners===void 0?_.defaultMaxListeners:e._maxListeners}_.prototype.getMaxListeners=function(){return St(this)};_.prototype.emit=function(t){for(var n=[],r=1;r<arguments.length;r++)n.push(arguments[r]);var i=t==="error",o=this._events;if(o!==void 0)i=i&&o.error===void 0;else if(!i)return!1;if(i){var s;if(n.length>0&&(s=n[0]),s instanceof Error)throw s;var a=new Error("Unhandled error."+(s?" ("+s.message+")":""));throw a.context=s,a}var l=o[t];if(l===void 0)return!1;if(typeof l=="function")vt(l,this,n);else for(var c=l.length,u=At(l,c),r=0;r<c;++r)vt(u[r],this,n);return!0};function Et(e,t,n,r){var i,o,s;if(ge(n),o=e._events,o===void 0?(o=e._events=Object.create(null),e._eventsCount=0):(o.newListener!==void 0&&(e.emit("newListener",t,n.listener?n.listener:n),o=e._events),s=o[t]),s===void 0)s=o[t]=n,++e._eventsCount;else if(typeof s=="function"?s=o[t]=r?[n,s]:[s,n]:r?s.unshift(n):s.push(n),i=St(e),i>0&&s.length>i&&!s.warned){s.warned=!0;var a=new Error("Possible EventEmitter memory leak detected. "+s.length+" "+String(t)+" listeners added. Use emitter.setMaxListeners() to increase limit");a.name="MaxListenersExceededWarning",a.emitter=e,a.type=t,a.count=s.length,lr(a)}return e}_.prototype.addListener=function(t,n){return Et(this,t,n,!1)};_.prototype.on=_.prototype.addListener;_.prototype.prependListener=function(t,n){return Et(this,t,n,!0)};function cr(){if(!this.fired)return this.target.removeListener(this.type,this.wrapFn),this.fired=!0,arguments.length===0?this.listener.call(this.target):this.listener.apply(this.target,arguments)}function _t(e,t,n){var r={fired:!1,wrapFn:void 0,target:e,type:t,listener:n},i=cr.bind(r);return i.listener=n,r.wrapFn=i,i}_.prototype.once=function(t,n){return ge(n),this.on(t,_t(this,t,n)),this};_.prototype.prependOnceListener=function(t,n){return ge(n),this.prependListener(t,_t(this,t,n)),this};_.prototype.removeListener=function(t,n){var r,i,o,s,a;if(ge(n),i=this._events,i===void 0)return this;if(r=i[t],r===void 0)return this;if(r===n||r.listener===n)--this._eventsCount===0?this._events=Object.create(null):(delete i[t],i.removeListener&&this.emit("removeListener",t,r.listener||n));else if(typeof r!="function"){for(o=-1,s=r.length-1;s>=0;s--)if(r[s]===n||r[s].listener===n){a=r[s].listener,o=s;break}if(o<0)return this;o===0?r.shift():ur(r,o),r.length===1&&(i[t]=r[0]),i.removeListener!==void 0&&this.emit("removeListener",t,a||n)}return this};_.prototype.off=_.prototype.removeListener;_.prototype.removeAllListeners=function(t){var n,r,i;if(r=this._events,r===void 0)return this;if(r.removeListener===void 0)return arguments.length===0?(this._events=Object.create(null),this._eventsCount=0):r[t]!==void 0&&(--this._eventsCount===0?this._events=Object.create(null):delete r[t]),this;if(arguments.length===0){var o=Object.keys(r),s;for(i=0;i<o.length;++i)s=o[i],s!=="removeListener"&&this.removeAllListeners(s);return this.removeAllListeners("removeListener"),this._events=Object.create(null),this._eventsCount=0,this}if(n=r[t],typeof n=="function")this.removeListener(t,n);else if(n!==void 0)for(i=n.length-1;i>=0;i--)this.removeListener(t,n[i]);return this};function Ct(e,t,n){var r=e._events;if(r===void 0)return[];var i=r[t];return i===void 0?[]:typeof i=="function"?n?[i.listener||i]:[i]:n?hr(i):At(i,i.length)}_.prototype.listeners=function(t){return Ct(this,t,!0)};_.prototype.rawListeners=function(t){return Ct(this,t,!1)};_.listenerCount=function(e,t){return typeof e.listenerCount=="function"?e.listenerCount(t):Tt.call(e,t)};_.prototype.listenerCount=Tt;function Tt(e){var t=this._events;if(t!==void 0){var n=t[e];if(typeof n=="function")return 1;if(n!==void 0)return n.length}return 0}_.prototype.eventNames=function(){return this._eventsCount>0?me(this._events):[]};function At(e,t){for(var n=new Array(t),r=0;r<t;++r)n[r]=e[r];return n}function ur(e,t){for(;t+1<e.length;t++)e[t]=e[t+1];e.pop()}function hr(e){for(var t=new Array(e.length),n=0;n<t.length;++n)t[n]=e[n].listener||e[n];return t}function dr(e,t){return new Promise(function(n,r){function i(s){e.removeListener(t,o),r(s)}function o(){typeof e.removeListener=="function"&&e.removeListener("error",i),n([].slice.call(arguments))}It(e,t,o,{once:!0}),t!=="error"&&fr(e,i,{once:!0})})}function fr(e,t,n){typeof e.on=="function"&&It(e,"error",t,n)}function It(e,t,n,r){if(typeof e.on=="function")r.once?e.once(t,n):e.on(t,n);else if(typeof e.addEventListener=="function")e.addEventListener(t,function i(o){r.once&&e.removeEventListener(t,i),n(o)});else throw new TypeError('The "emitter" argument must be of type EventEmitter. Received type '+typeof e)}});L();L();var je=Je(Bt(),1),pr=Object.create,$t=Object.defineProperty,mr=Object.getOwnPropertyDescriptor,gr=Object.getOwnPropertyNames,yr=Object.getPrototypeOf,wr=Object.prototype.hasOwnProperty,zt=(e,t)=>()=>(t||e((t={exports:{}}).exports,t),t.exports),br=(e,t,n,r)=>{if(t&&typeof t=="object"||typeof t=="function")for(var i=gr(t),o=0,s=i.length,a;o<s;o++)a=i[o],!wr.call(e,a)&&a!==n&&$t(e,a,{get:(l=>t[l]).bind(null,a),enumerable:!(r=mr(t,a))||r.enumerable});return e},vr=(e,t,n)=>(n=e==null?{}:pr(yr(e)),br(t||!e||!e.__esModule?$t(n,"default",{value:e,enumerable:!0}):n,e));function Se(e){if(typeof Uint8Array.prototype.setFromBase64=="function"){let i=new Uint8Array(Math.ceil(e.length/4*3)),{written:o}=i.setFromBase64(e);return i.slice(0,o)}let t=globalThis.Buffer;if(t!==void 0)return new Uint8Array(t.from(e,"base64"));let n=atob(e),r=new Uint8Array(n.length);for(let i=0;i<n.length;i++)r[i]=n.charCodeAt(i);return r}function Ee(e){if(typeof Uint8Array.prototype.toBase64=="function")return e.toBase64();let t=globalThis.Buffer;if(t!==void 0)return t.from(e).toString("base64");let n=[];for(let r=0;r<e.length;r+=32768)n.push(String.fromCharCode(...e.subarray(r,r+32768)));return btoa(n.join(""))}function jt(e){let t=[],n=0,r="";for(let i of e)i==="("?n++:i===")"&&n--,i===","&&n===0?(t.push(r.trim()),r=""):r+=i;return r.trim()&&t.push(r.trim()),t}function xr(e){return e>="0"&&e<="9"||e>="a"&&e<="f"||e>="A"&&e<="F"}function ye(e){return e===" "||e==="	"||e===`
`||e==="\r"||e==="\f"}function Wt(e,t){let n=t+1;for(;n<e.length&&n<t+7&&xr(e[n]);)n++;if(n>t+1){let i=Number.parseInt(e.slice(t+1,n),16),o=n-1,s=e[o+1];return s==="\r"?o+=e[o+2]===`
`?2:1:(s==="	"||s===`
`||s==="\f"||s===" ")&&o++,{text:i===0||i>1114111?"\uFFFD":String.fromCodePoint(i),end:o}}let r=e[t+1];return r===void 0?{text:"\uFFFD",end:t}:{text:r,end:t+1}}function qt(e,t,n){let r="",i=t;for(;i<e.length;){let o=e[i];if(o===n)return{text:r,end:i};if(o===`
`||o==="\r"||o==="\f")return;if(o==="\\"){let s=e[i+1];if(s===void 0){i++;continue}if(s===`
`||s==="\f"){i+=2;continue}if(s==="\r"){i+=e[i+2]===`
`?3:2;continue}let a=Wt(e,i);r+=a.text,i=a.end+1;continue}r+=o,i++}}function kr(e){return e<=8||e===11||e>=14&&e<=31||e===127}function Sr(e,t){let n=t;for(;ye(e[n]);)n++;let r=e[n];if(r==='"'||r==="'"){let o=qt(e,n+1,r);if(!o)return;for(n=o.end+1;ye(e[n]);)n++;return n<e.length&&e[n]!==")"?void 0:o.text}let i="";for(;n<e.length;){let o=e[n];if(o===")")return i;if(ye(o)){for(;ye(e[n]);)n++;return n>=e.length||e[n]===")"?i:void 0}if(o==='"'||o==="'"||o==="("||kr(e.charCodeAt(n)))return;if(o==="\\"){let s=e[n+1];if(s===`
`||s==="\r"||s==="\f")return;let a=Wt(e,n);i+=a.text,n=a.end+1;continue}i+=o,n++}return i}function Yt(e){for(let t=0;t<e.length;t++){let n=e[t];if(n==='"'||n==="'"){let r=qt(e,t+1,n);if(!r)return;t=r.end;continue}if(n==="\\"){t++;continue}if((n==="u"||n==="U")&&e.slice(t+1,t+4).toLowerCase()==="rl("&&!/[a-z0-9_-]/i.test(e[t-1]??""))return Sr(e,t+4)||void 0}}function Ht(e){if(!e.startsWith("data:"))return;let t=e.indexOf(",");if(t<0)return;let n=e.slice(0,t),r=e.slice(t+1),i=n.slice(5).split(";")[0];if(/;base64/i.test(n))try{return{bytes:Se(r),mime:i}}catch{return}let o;try{o=decodeURIComponent(r)}catch{o=r}return{bytes:new TextEncoder().encode(o),mime:i}}function Xt(e){let t=Ht(e);return t?new TextDecoder().decode(t.bytes):void 0}function Vt(e){return e.startsWith("data:")?e.startsWith("data:image/svg+xml"):e.split(/[?#]/)[0].toLowerCase().endsWith(".svg")}function De(e){switch(e.split(";")[0].trim().toLowerCase()){case"image/png":return"png";case"image/jpeg":case"image/jpg":return"jpg";case"image/gif":return"gif";case"image/webp":return"webp";case"image/svg+xml":return"svg";case"image/avif":return"avif";case"image/bmp":return"bmp";case"image/x-icon":case"image/vnd.microsoft.icon":return"ico";default:return}}function Gt(e){switch(e.split(";")[0].trim().toLowerCase()){case"font/woff2":case"application/font-woff2":return"woff2";case"font/woff":case"application/font-woff":return"woff";case"font/ttf":case"application/x-font-ttf":case"application/font-sfnt":return"ttf";case"font/otf":case"application/x-font-otf":return"otf";default:return}}function Er(e){let t=[];for(let n of jt(e)){if(!n.includes("url("))continue;let r=Yt(n);if(!r)continue;let i=n.match(/format\(\s*(['"]?)([^'")]+)\1\s*\)/i)?.[2]?.toLowerCase().trim();t.push({url:r,format:i})}return t}var _r={woff2:0,woff:1,ttf:2,truetype:2,otf:3,opentype:3},$e={woff2:"woff2",woff:"woff",truetype:"ttf",ttf:"ttf",opentype:"otf",otf:"otf"};function Cr(e){return e===void 0?void 0:$e[e.toLowerCase().trim()]}function Tr(e){if(e.format&&$e[e.format])return $e[e.format];if(e.url.startsWith("data:")){let n=Gt(e.url.slice(5).split(/[;,]/)[0].toLowerCase());if(n)return n}let t=e.url.split(/[?#]/)[0].toLowerCase().match(/\.(woff2|woff|ttf|otf)$/);return t?t[1]:void 0}function Rt(e){let t=Tr(e);return t===void 0?1/0:_r[t]??1/0}function Ar(e){let t=Er(e);if(t.length!==0)return t.reduce((n,r)=>Rt(r)<Rt(n)?r:n)}var We=new Set(["avif","bmp","gif","ico","jpg","png","svg","webp"]),Kt=new Set(["otf","ttf","woff","woff2"]),Zt=new Set(["png","jpg","gif","webp","bmp","svg"]);function qe(e){switch(e){case"jpg":return"image/jpeg";case"svg":return"image/svg+xml";case"ico":return"image/x-icon";case"avif":case"bmp":case"gif":case"png":case"webp":return`image/${e}`;case"otf":case"ttf":case"woff":case"woff2":return`font/${e}`}}var H=e=>typeof e=="object"&&!!e&&!Array.isArray(e),P=e=>typeof e=="number"&&Number.isFinite(e),O=e=>e===void 0||typeof e=="string",xe=e=>e===void 0||typeof e=="boolean";function Me(e){return H(e)&&P(e.x)&&P(e.y)&&P(e.w)&&P(e.h)}function Ft(e){return H(e)&&Object.values(e).every(t=>typeof t=="string")}function Ir(e){return e===void 0||H(e)&&P(e.w)&&P(e.h)}function Br(e){return e===void 0||H(e)&&P(e.x)&&P(e.y)}function Rr(e){return typeof e.tag=="string"&&Me(e.rect)&&Ft(e.style)&&Array.isArray(e.children)&&O(e.componentName)&&Ir(e.box)&&(e.styleScale===void 0||P(e.styleScale))&&(e.dataset===void 0||Ft(e.dataset))&&O(e.htmlId)&&O(e.href)&&O(e.inputType)&&O(e.text)&&xe(e.isTextLeaf)&&(e.textRect===void 0||Me(e.textRect))&&O(e.imageSrc)&&O(e.svgSource)&&O(e.maskSrc)&&xe(e.rasterize)&&O(e.embedSrc)&&(e.captureRect===void 0||Me(e.captureRect))&&Br(e.scroll)&&xe(e.enabled)}function Fr(e){if(!H(e))return!1;let t=[e];for(;t.length>0;){let n=t.pop();if(!n||!Rr(n))return!1;for(let r of n.children){if(!H(r))return!1;t.push(r)}}return!0}function Ur(e){return H(e)&&typeof e.family=="string"&&typeof e.src=="string"&&O(e.weight)&&O(e.style)}function Lr(e){return H(e)&&typeof e.url=="string"&&H(e.viewport)&&P(e.viewport.w)&&P(e.viewport.h)&&(e.documentHeight===void 0||P(e.documentHeight)&&e.documentHeight>0)&&P(e.dpr)&&Fr(e.root)&&O(e.pageBackground)&&(e.fontFaces===void 0||Array.isArray(e.fontFaces)&&e.fontFaces.every(Ur))&&xe(e.truncated)}function Ut(e){return{base64:Ee(new Uint8Array(e.fileContents)),contentType:qe(e.format),url:e.url}}function Nr(e,t={fonts:[],images:[]}){if(!Lr(e))throw Error("Cannot copy an invalid browser import snapshot.");if(t.fonts.some(r=>!Kt.has(r.format))||t.images.some(r=>!We.has(r.format)))throw Error("Cannot copy invalid browser import assets.");let n={fonts:t.fonts.map(Ut),images:t.images.map(Ut),snapshot:e,version:1};return JSON.stringify(n)}function Jt(e,t,n){if(e.width<=0||e.height<=0||n.width<=0||n.height<=0)return;let r=Qt(t),i=Or(n,e,r.backgroundSize),o=Nt(i,e,r.backgroundPosition);if((o.x<-.5||o.y<-.5)&&i.width<=e.width+1&&i.height<=e.height+1&&(n.width>e.width+1||n.height>e.height+1)){let a=n.width>0?e.width/n.width:1;i={width:e.width,height:F(n.height*a)},o=Nt(i,e,r.backgroundPosition)}if(i.width<=e.width+1&&i.height<=e.height+1&&o.x>=-.5&&o.y>=-.5)return;let s=Pr(n,e,i,o);if(s&&!(s.x<=1&&s.y<=1&&s.width>=n.width-1&&s.height>=n.height-1))return s}function Pr(e,t,n,r){if(n.width<1||n.height<1)return;let i=e.width/n.width,o=e.height/n.height,s=-r.x*i,a=-r.y*o,l=t.width*i,c=t.height*o,u=Math.max(0,s),h=Math.max(0,a),y=Math.min(e.width,s+l),g=Math.min(e.height,a+c),f=y-u,p=g-h;if(!(f<1||p<1))return{x:F(u),y:F(h),width:F(f),height:F(p)}}function Mr(e){return Qt(e)}function Qt(e){let t=Lt(e.backgroundImage??""),n=0;for(let i=0;i<t.length;i++)if(t[i].includes("url(")){n=i;break}let r=(i,o)=>{let s=Lt(i??o);return s.length>0?s[n%s.length]:o};return{backgroundSize:r(e.backgroundSize,"auto"),backgroundPosition:r(e.backgroundPosition,"0% 0%"),backgroundRepeat:r(e.backgroundRepeat,"repeat")}}function Lt(e){let t=e.trim();if(!t)return[];let n=[],r=0,i=0;for(let o=0;o<t.length;o++){let s=t[o];s==="("?r++:s===")"?r=Math.max(0,r-1):s===","&&r===0&&(n.push(t.slice(i,o).trim()),i=o+1)}return n.push(t.slice(i).trim()),n.filter(o=>o.length>0)}function Or(e,t,n){let r=(n??"auto").trim().toLowerCase();if(r==="cover"){let l=Math.max(t.width/e.width,t.height/e.height);return{width:F(e.width*l),height:F(e.height*l)}}if(r==="contain"){let l=Math.min(t.width/e.width,t.height/e.height);return{width:F(e.width*l),height:F(e.height*l)}}let i=r.split(/\s+/),o=(l,c,u)=>{if(!l||l==="auto")return u;if(l.endsWith("%"))return F(Number.parseFloat(l)/100*c);let h=en(l);return h==null?u:F(h)};if(i.length===1){if(i[0]==="auto")return{width:e.width,height:e.height};let l=o(i[0],t.width,e.width),c=e.width>0?l/e.width:1;return{width:l,height:F(e.height*c)}}let s=!i[0]||i[0]==="auto",a=!i[1]||i[1]==="auto";if(s&&a)return{width:e.width,height:e.height};if(!s&&a){let l=o(i[0],t.width,e.width),c=e.width>0?l/e.width:1;return{width:l,height:F(e.height*c)}}if(s&&!a){let l=o(i[1],t.height,e.height),c=e.height>0?l/e.height:1;return{width:F(e.width*c),height:l}}return{width:o(i[0],t.width,e.width),height:o(i[1],t.height,e.height)}}function Nt(e,t,n){let r=(n??"0% 0%").trim().toLowerCase().split(/\s+/),i=(o,s,a)=>{if(o.endsWith("%"))return F(Number.parseFloat(o)/100*(s-a));let l=en(o);return l==null?0:F(l)};return r.length===1?{x:i(r[0],t.width,e.width),y:F((t.height-e.height)/2)}:{x:i(r[0],t.width,e.width),y:i(r[1],t.height,e.height)}}function en(e){if(!e)return;let t=e.trim().match(/^(-?[\d.]+)(px)?$/i);if(!t)return;let n=Number.parseFloat(t[1]);return Number.isFinite(n)?n:void 0}function F(e){return Math.round(e*100)/100}var tn=new Set(["invert","grayscale","brightness","contrast","saturate","sepia","hue-rotate","opacity"]);function nn(e){if(!e||e==="none")return[];let t=[],n=0;for(;n<e.length;){for(;n<e.length&&/\s/.test(e[n]);)n++;if(n>=e.length)break;let r=n;for(;n<e.length&&/[a-zA-Z0-9_-]/.test(e[n]);)n++;let i=e.slice(r,n);if(!i||e[n]!=="("){for(;n<e.length&&!/\s/.test(e[n]);)n++;continue}let o=n+1,s=0;for(;n<e.length;n++)if(e[n]==="(")s++;else if(e[n]===")"&&--s===0){t.push({name:i,args:e.slice(o,n),raw:e.slice(r,n+1)}),n++;break}}return t}function Pt(e,t){if(t.width<1||t.height<1)return;let n=$r(e);if(n.length===0)return;let r;for(let o of n){let s=Dr(o,t);s<=0||(!r||s>r.area)&&(r={tile:o,area:s})}if(!r)return;let i=t.width*t.height;if(!(r.area<i*.5&&r.area<r.tile.w*r.tile.h*.5))return jr(r.tile.markup)}function Dr(e,t){let n=Math.max(e.x,t.x),r=Math.max(e.y,t.y),i=Math.min(e.x+e.w,t.x+t.width),o=Math.min(e.y+e.h,t.y+t.height);return Math.max(0,i-n)*Math.max(0,o-r)}function $r(e){let t=e.match(/<svg\b[^>]*>/i);if(!t||t.index==null)return[];let n=t.index+t[0].length,r=e.lastIndexOf("</svg>");if(r<=n)return[];let i=e.slice(n,r),o=[],s=0;for(;s<i.length;){let a=i.slice(s).search(/<svg\b/i);if(a<0)break;let l=s+a,c=i.indexOf(">",l);if(c<0)break;let u=i.slice(l,c+1),h=zr(i,c+1);if(h<0)break;let y=i.slice(l,h),g=rn(u),f=g.width,p=g.height;f!=null&&p!=null&&f>0&&p>0&&o.push({x:g.x??0,y:g.y??0,w:f,h:p,markup:y}),s=h}return o}function zr(e,t){let n=1,r=t;for(;r<e.length&&n>0;){let i=e.slice(r).search(/<svg\b/i),o=e.slice(r).search(/<\/svg>/i);if(o<0)return-1;if(i>=0&&i<o){n++,r+=i+4;continue}if(n--,r+=o+6,n===0)return r}return-1}function rn(e){let t=n=>{let r=e.match(RegExp(`\\b${n}\\s*=\\s*["']([^"']+)["']`,"i"));if(!r)return;let i=Number.parseFloat(r[1]);return Number.isFinite(i)?i:void 0};return{x:t("x"),y:t("y"),width:t("width"),height:t("height")}}function jr(e){let t=e.trim();return t=t.replace(/\s\bx\s*=\s*["'][^"']*["']/i,""),t=t.replace(/\s\by\s*=\s*["'][^"']*["']/i,""),t=t.replace(/\bxlink:href\s*=/gi,"href="),t=t.replace(/\sxmlns:xlink\s*=\s*["'][^"']*["']/i,""),/\sxmlns\s*=/i.test(t)||(t=t.replace(/<svg\b/i,'<svg xmlns="http://www.w3.org/2000/svg"')),t.startsWith("<?xml")||(t=`<?xml version="1.0" encoding="UTF-8"?>${t}`),t}function Wr(e){let t=e.match(/<svg\b[^>]*>/i)?.[0];if(!t)return;let n=rn(t);if(n.width!=null&&n.height!=null&&n.width>0&&n.height>0)return{width:n.width,height:n.height};let r=t.match(/\bviewBox\s*=\s*["']([^"']+)["']/i)?.[1];if(!r)return;let i=r.trim().split(/[\s,]+/).map(Number.parseFloat);if(i.length>=4&&Number.isFinite(i[2])&&Number.isFinite(i[3])&&i[2]>0&&i[3]>0)return{width:i[2],height:i[3]}}var qr;(function(e){e[e.File=0]="File",e[e.RecoveredBackup=1]="RecoveredBackup"})(qr||={});var D;(function(e){e[e.Saved=0]="Saved",e[e.NothingToSave=1]="NothingToSave",e[e.Cancelled=2]="Cancelled",e[e.DiskFull=3]="DiskFull",e[e.NotPermitted=4]="NotPermitted",e[e.ReadOnlyDisk=5]="ReadOnlyDisk",e[e.FolderMissing=6]="FolderMissing",e[e.FileInUse=7]="FileInUse",e[e.DocumentUnreadable=8]="DocumentUnreadable",e[e.WriteFailed=9]="WriteFailed"})(D||={});var Yr;(function(e){e[e.File=0]="File",e[e.Managed=1]="Managed",e[e.Bundled=2]="Bundled"})(Yr||={});var Hr;(function(e){e[e.None=0]="None",e[e.Snapshot=1]="Snapshot",e[e.Artwork=2]="Artwork"})(Hr||={});var Xr;(function(e){e[e.FromRecents=0]="FromRecents",e[e.Delete=1]="Delete"})(Xr||={});var Vr;(function(e){e[e.NewFile=0]="NewFile",e[e.Document=1]="Document",e[e.OpenDialog=2]="OpenDialog"})(Vr||={});var Gr=class j{constructor(t,n,r,i,o){this.scheme=t,this.authority=n,this.path=r,this.query=i,this.fragment=o}static from(t){let n=t.match(j.uriRegex);return n?new j(n[1],n[2],n[3],n[4],n[5]):void 0}get isRelative(){return this.scheme===void 0}get isAbsolute(){return!this.isRelative}get decodedPath(){return decodeURIComponent(this.path)}withBase(t){if(t.isRelative)throw Error("Base URI must be absolute!");let n,r,i,o;return this.scheme===void 0?(this.authority===void 0?(this.path===""?(i=t.path,o=this.query===void 0?t.query:this.query):(this.path.startsWith("/")?i=we(this.path):(i=Kr(this,t),i=we(i)),o=this.query),r=t.authority):(r=this.authority,i=we(this.path),o=this.query),n=t.scheme):(n=this.scheme,r=this.authority,i=we(this.path),o=this.query),new j(n,r,i,o,this.fragment)}relativeTo(t){if(this.isRelative||t.isRelative)throw Error("Both URIs must be absolute!");if(this.scheme!==t.scheme||this.authority!==t.authority)return this;if(this.path===t.path)return this.query===t.query?new j(void 0,void 0,"",void 0,this.fragment):this.query===void 0?this.path===""||!Mt(this.path)?new j(void 0,this.authority,this.path,this.query,this.fragment):new j(void 0,void 0,this.path,this.query,this.fragment):new j(void 0,void 0,"",this.query,this.fragment);if(this.path==="")return new j(void 0,this.authority,this.path,this.query,this.fragment);{let n=this.path.split("/"),r=t.path.split("/"),i=[],o=0;for(;o<n.length-1&&o<r.length-1&&n[o]===r[o];)o++;for(let a=o;a<r.length-1;a++)i.push("..");for(;o<n.length;)i.push(n[o]),o++;let s=i.join("/");return(s===""||!Mt(s))&&(s=`./${s}`),new j(void 0,void 0,s,this.query,this.fragment)}}toString(){return`${this.scheme??""}${this.authority??""}${this.path??""}${this.query??""}${this.fragment??""}`}};Gr.uriRegex=/^([^:/?#]+:)?(\/\/[^/?#]*)?([^?#]*)(\?[^#]*)?(#.*)?$/;function Mt(e){if(e.startsWith("//"))return!1;let t=e.indexOf(":");if(t<0)return!0;let n=e.indexOf("/");return n<0?!1:n<t}function Kr(e,t){if(t.authority!==void 0&&t.path==="")return`/${e.path}`;{let n=t.path.lastIndexOf("/");return n<0?e.path:t.path.substring(0,n+1).concat(e.path)}}function we(e){let t="";for(;e.length!==0;)if(e.startsWith("../"))e=e.substring(3);else if(e.startsWith("./"))e=e.substring(2);else if(e.startsWith("/./")||e==="/.")e=e.substring(2);else if(e.startsWith("/../")||e==="/.."){e=e.substring(3);let n=t.lastIndexOf("/");t=n<0?"":t.substring(0,n)}else if(e==="."||e==="..")e="";else{let n=e.indexOf("/",1);n===-1?(t+=e,e=""):(t+=e.substring(0,n),e=e.substring(n))}return t}D.DiskFull,D.NotPermitted,D.ReadOnlyDisk,D.FolderMissing,D.FileInUse,D.DocumentUnreadable,D.WriteFailed,D.Saved,D.Cancelled,D.NothingToSave;function Q(e){let t=`ftyp${e}`,n=new Uint8Array(12),r=new Uint8Array(12);for(let i=0;i<t.length;i++)n[i+4]=t.charCodeAt(i),r[i+4]=255;return{magic:n,mask:r}}var Zr=[{magic:new Uint8Array([137,80,78,71,13,10,26,10]),mime:"image/png",ext:"png"},{magic:new Uint8Array([71,73,70,56,55,97]),mime:"image/gif",ext:"gif"},{magic:new Uint8Array([71,73,70,56,57,97]),mime:"image/gif",ext:"gif"},{magic:new Uint8Array([255,216,255]),mime:"image/jpeg",ext:"jpg"},{magic:new Uint8Array([82,73,70,70,0,0,0,0,87,69,66,80]),mask:new Uint8Array([255,255,255,255,0,0,0,0,255,255,255,255]),mime:"image/webp",ext:"webp"},{...Q("avif"),mime:"image/avif",ext:"avif"},{...Q("avis"),mime:"image/avif",ext:"avif"},{...Q("heic"),mime:"image/heic",ext:"heic"},{...Q("heix"),mime:"image/heic",ext:"heic"},{...Q("hevc"),mime:"image/heic",ext:"heic"},{...Q("mif1"),mime:"image/heif",ext:"heif"},{...Q("msf1"),mime:"image/heif",ext:"heif"},{magic:new Uint8Array([0,0,1,0]),mime:"image/x-icon",ext:"ico"},{magic:new Uint8Array([66,77]),mime:"image/bmp",ext:"bmp"}];function Jr(e,t,n){if(e.length<t.length)return!1;for(let r=0;r<t.length;r++)if(!(n&&n[r]===0)&&t[r]!==e[r])return!1;return!0}function on(e){for(let t of Zr)if(Jr(e,t.magic,t.mask))return t}var Qr=["remove-background","vectorize-image"],ei=["replace-background"];[...Qr,...ei];var ti;(function(e){e[e.Sent=0]="Sent",e[e.Unreachable=1]="Unreachable"})(ti||={});var ni;(function(e){e[e.Disposed=0]="Disposed",e[e.ConnectionLost=1]="ConnectionLost"})(ni||={});var ri=new class{constructor(){this.config={level:"debug",enabled:!0},this.levels={debug:0,info:1,warn:2,error:3}}setLevel(e){this.config.level=e}setEnabled(e){this.config.enabled=e}shouldLog(e){return this.config.enabled&&this.levels[e]>=this.levels[this.config.level]}debug(...e){this.shouldLog("debug")&&console.log("[DEBUG]",...e)}info(...e){this.shouldLog("info")&&console.info("[INFO]",...e)}warn(...e){this.shouldLog("warn")&&console.warn("[WARN]",...e)}error(...e){this.shouldLog("error")&&console.error("[ERROR]",...e)}};zt(((e,t)=>{var n=Object.prototype.hasOwnProperty,r="~";function i(){}Object.create&&(i.prototype=Object.create(null),new i().__proto__||(r=!1));function o(c,u,h){this.fn=c,this.context=u,this.once=h||!1}function s(c,u,h,y,g){if(typeof h!="function")throw TypeError("The listener must be a function");var f=new o(h,y||c,g),p=r?r+u:u;return c._events[p]?c._events[p].fn?c._events[p]=[c._events[p],f]:c._events[p].push(f):(c._events[p]=f,c._eventsCount++),c}function a(c,u){--c._eventsCount===0?c._events=new i:delete c._events[u]}function l(){this._events=new i,this._eventsCount=0}l.prototype.eventNames=function(){var c=[],u,h;if(this._eventsCount===0)return c;for(h in u=this._events)n.call(u,h)&&c.push(r?h.slice(1):h);return Object.getOwnPropertySymbols?c.concat(Object.getOwnPropertySymbols(u)):c},l.prototype.listeners=function(c){var u=r?r+c:c,h=this._events[u];if(!h)return[];if(h.fn)return[h.fn];for(var y=0,g=h.length,f=Array(g);y<g;y++)f[y]=h[y].fn;return f},l.prototype.listenerCount=function(c){var u=r?r+c:c,h=this._events[u];return h?h.fn?1:h.length:0},l.prototype.emit=function(c,u,h,y,g,f){var p=r?r+c:c;if(!this._events[p])return!1;var m=this._events[p],S=arguments.length,b,v;if(m.fn){switch(m.once&&this.removeListener(c,m.fn,void 0,!0),S){case 1:return m.fn.call(m.context),!0;case 2:return m.fn.call(m.context,u),!0;case 3:return m.fn.call(m.context,u,h),!0;case 4:return m.fn.call(m.context,u,h,y),!0;case 5:return m.fn.call(m.context,u,h,y,g),!0;case 6:return m.fn.call(m.context,u,h,y,g,f),!0}for(v=1,b=Array(S-1);v<S;v++)b[v-1]=arguments[v];m.fn.apply(m.context,b)}else{var ee=m.length,T;for(v=0;v<ee;v++)switch(m[v].once&&this.removeListener(c,m[v].fn,void 0,!0),S){case 1:m[v].fn.call(m[v].context);break;case 2:m[v].fn.call(m[v].context,u);break;case 3:m[v].fn.call(m[v].context,u,h);break;case 4:m[v].fn.call(m[v].context,u,h,y);break;default:if(!b)for(T=1,b=Array(S-1);T<S;T++)b[T-1]=arguments[T];m[v].fn.apply(m[v].context,b)}}return!0},l.prototype.on=function(c,u,h){return s(this,c,u,h,!1)},l.prototype.once=function(c,u,h){return s(this,c,u,h,!0)},l.prototype.removeListener=function(c,u,h,y){var g=r?r+c:c;if(!this._events[g])return this;if(!u)return a(this,g),this;var f=this._events[g];if(f.fn)f.fn===u&&(!y||f.once)&&(!h||f.context===h)&&a(this,g);else{for(var p=0,m=[],S=f.length;p<S;p++)(f[p].fn!==u||y&&!f[p].once||h&&f[p].context!==h)&&m.push(f[p]);m.length?this._events[g]=m.length===1?m[0]:m:a(this,g)}return this},l.prototype.removeAllListeners=function(c){var u;return c?(u=r?r+c:c,this._events[u]&&a(this,u)):(this._events=new i,this._eventsCount=0),this},l.prototype.off=l.prototype.removeListener,l.prototype.addListener=l.prototype.on,l.prefixed=r,l.EventEmitter=l,t!==void 0&&(t.exports=l)}))();var ii;(function(e){e[e.Active=0]="Active",e[e.Suspended=1]="Suspended",e[e.Closed=2]="Closed"})(ii||={});var oi;(function(e){e[e.DocumentFile=0]="DocumentFile",e[e.BackupFile=1]="BackupFile",e[e.None=2]="None"})(oi||={});var si;(function(e){e[e.KeepBackup=0]="KeepBackup",e[e.DiscardBackup=1]="DiscardBackup"})(si||={});var ai;(function(e){e[e.Saved=0]="Saved",e[e.Serialized=1]="Serialized",e[e.Unserialized=2]="Unserialized"})(ai||={});var sn=vr(zt(((e,t)=>{var n=(()=>{var r=Object.defineProperty,i=Object.getOwnPropertyDescriptor,o=Object.getOwnPropertyNames,s=Object.getOwnPropertySymbols,a=Object.prototype.hasOwnProperty,l=Object.prototype.propertyIsEnumerable,c=(T,C,I)=>C in T?r(T,C,{enumerable:!0,configurable:!0,writable:!0,value:I}):T[C]=I,u=(T,C)=>{for(var I in C||={})a.call(C,I)&&c(T,I,C[I]);if(s)for(var I of s(C))l.call(C,I)&&c(T,I,C[I]);return T},h=(T,C)=>{for(var I in C)r(T,I,{get:C[I],enumerable:!0})},y=(T,C,I,ce)=>{if(C&&typeof C=="object"||typeof C=="function")for(let G of o(C))!a.call(T,G)&&G!==I&&r(T,G,{get:()=>C[G],enumerable:!(ce=i(C,G))||ce.enumerable});return T},g=T=>y(r({},"__esModule",{value:!0}),T),f=(T,C,I)=>c(T,typeof C=="symbol"?C:C+"",I),p={};h(p,{DEFAULT_OPTIONS:()=>b,DEFAULT_UUID_LENGTH:()=>S,default:()=>ee});var m="5.3.2",S=6,b={dictionary:"alphanum",shuffle:!0,debug:!1,length:S,counter:0},v=class{constructor(T={}){f(this,"counter"),f(this,"debug"),f(this,"dict"),f(this,"version"),f(this,"dictIndex",0),f(this,"dictRange",[]),f(this,"lowerBound",0),f(this,"upperBound",0),f(this,"dictLength",0),f(this,"uuidLength"),f(this,"_digit_first_ascii",48),f(this,"_digit_last_ascii",58),f(this,"_alpha_lower_first_ascii",97),f(this,"_alpha_lower_last_ascii",123),f(this,"_hex_last_ascii",103),f(this,"_alpha_upper_first_ascii",65),f(this,"_alpha_upper_last_ascii",91),f(this,"_number_dict_ranges",{digits:[this._digit_first_ascii,this._digit_last_ascii]}),f(this,"_alpha_dict_ranges",{lowerCase:[this._alpha_lower_first_ascii,this._alpha_lower_last_ascii],upperCase:[this._alpha_upper_first_ascii,this._alpha_upper_last_ascii]}),f(this,"_alpha_lower_dict_ranges",{lowerCase:[this._alpha_lower_first_ascii,this._alpha_lower_last_ascii]}),f(this,"_alpha_upper_dict_ranges",{upperCase:[this._alpha_upper_first_ascii,this._alpha_upper_last_ascii]}),f(this,"_alphanum_dict_ranges",{digits:[this._digit_first_ascii,this._digit_last_ascii],lowerCase:[this._alpha_lower_first_ascii,this._alpha_lower_last_ascii],upperCase:[this._alpha_upper_first_ascii,this._alpha_upper_last_ascii]}),f(this,"_alphanum_lower_dict_ranges",{digits:[this._digit_first_ascii,this._digit_last_ascii],lowerCase:[this._alpha_lower_first_ascii,this._alpha_lower_last_ascii]}),f(this,"_alphanum_upper_dict_ranges",{digits:[this._digit_first_ascii,this._digit_last_ascii],upperCase:[this._alpha_upper_first_ascii,this._alpha_upper_last_ascii]}),f(this,"_hex_dict_ranges",{decDigits:[this._digit_first_ascii,this._digit_last_ascii],alphaDigits:[this._alpha_lower_first_ascii,this._hex_last_ascii]}),f(this,"_dict_ranges",{_number_dict_ranges:this._number_dict_ranges,_alpha_dict_ranges:this._alpha_dict_ranges,_alpha_lower_dict_ranges:this._alpha_lower_dict_ranges,_alpha_upper_dict_ranges:this._alpha_upper_dict_ranges,_alphanum_dict_ranges:this._alphanum_dict_ranges,_alphanum_lower_dict_ranges:this._alphanum_lower_dict_ranges,_alphanum_upper_dict_ranges:this._alphanum_upper_dict_ranges,_hex_dict_ranges:this._hex_dict_ranges}),f(this,"log",(...w)=>{let k=[...w];if(k[0]=`[short-unique-id] ${w[0]}`,this.debug===!0&&typeof console<"u"&&console!==null){console.log(...k);return}}),f(this,"_normalizeDictionary",(w,k)=>{let x;if(w&&Array.isArray(w)&&w.length>1)x=w;else{x=[],this.dictIndex=0;let A=`_${w}_dict_ranges`,E=this._dict_ranges[A],B=0;for(let[,ae]of Object.entries(E)){let[W,ue]=ae;B+=Math.abs(ue-W)}x=Array(B);let K=0;for(let[,ae]of Object.entries(E)){this.dictRange=ae,this.lowerBound=this.dictRange[0],this.upperBound=this.dictRange[1];let W=this.lowerBound<=this.upperBound,ue=this.lowerBound,Ke=this.upperBound;if(W)for(let q=ue;q<Ke;q++)x[K++]=String.fromCharCode(q),this.dictIndex=q;else for(let q=ue;q>Ke;q--)x[K++]=String.fromCharCode(q),this.dictIndex=q}x.length=K}if(k){let A=x.length;for(let E=A-1;E>0;E--){let B=Math.floor(Math.random()*(E+1));[x[E],x[B]]=[x[B],x[E]]}}return x}),f(this,"setDictionary",(w,k)=>{this.dict=this._normalizeDictionary(w,k),this.dictLength=this.dict.length,this.setCounter(0)}),f(this,"seq",()=>this.sequentialUUID()),f(this,"sequentialUUID",()=>{let w=this.dictLength,k=this.dict,x=this.counter,A=[];do{let B=x%w;x=Math.trunc(x/w),A.push(k[B])}while(x!==0);let E=A.join("");return this.counter+=1,E}),f(this,"rnd",(w=this.uuidLength||S)=>this.randomUUID(w)),f(this,"randomUUID",(w=this.uuidLength||S)=>{if(w==null||w<1)throw Error("Invalid UUID Length Provided");let k=Array(w),x=this.dictLength,A=this.dict;for(let E=0;E<w;E++)k[E]=A[Math.floor(Math.random()*x)];return k.join("")}),f(this,"fmt",(w,k)=>this.formattedUUID(w,k)),f(this,"formattedUUID",(w,k)=>{let x={$r:this.randomUUID,$s:this.sequentialUUID,$t:this.stamp};return w.replace(/\$[rs]\d{0,}|\$t0|\$t[1-9]\d{1,}/g,A=>{let E=A.slice(0,2),B=Number.parseInt(A.slice(2),10);return E==="$s"?x[E]().padStart(B,"0"):E==="$t"&&k?x[E](B,k):x[E](B)})}),f(this,"availableUUIDs",(w=this.uuidLength)=>Number.parseFloat(([...new Set(this.dict)].length**w).toFixed(0))),f(this,"_collisionCache",new Map),f(this,"approxMaxBeforeCollision",(w=this.availableUUIDs(this.uuidLength))=>{let k=w,x=this._collisionCache.get(k);if(x!==void 0)return x;let A=Number.parseFloat(Math.sqrt(Math.PI/2*w).toFixed(20));return this._collisionCache.set(k,A),A}),f(this,"collisionProbability",(w=this.availableUUIDs(this.uuidLength),k=this.uuidLength)=>Number.parseFloat((this.approxMaxBeforeCollision(w)/this.availableUUIDs(k)).toFixed(20))),f(this,"uniqueness",(w=this.availableUUIDs(this.uuidLength))=>{let k=Number.parseFloat((1-this.approxMaxBeforeCollision(w)/w).toFixed(20));return k>1?1:k<0?0:k}),f(this,"getVersion",()=>this.version),f(this,"stamp",(w,k)=>{let x=Math.floor((k||new Date)/1e3).toString(16);if(typeof w=="number"&&w===0)return x;if(typeof w!="number"||w<10)throw Error(["Param finalLength must be a number greater than or equal to 10,","or 0 if you want the raw hexadecimal timestamp"].join(`
`));let A=w-9,E=Math.round(Math.random()*(A>15?15:A)),B=this.randomUUID(A);return`${B.substring(0,E)}${x}${B.substring(E)}${E.toString(16)}`}),f(this,"parseStamp",(w,k)=>{if(k&&!/t0|t[1-9]\d{1,}/.test(k))throw Error("Cannot extract date from a formated UUID with no timestamp in the format");let x=k?k.replace(/\$[rs]\d{0,}|\$t0|\$t[1-9]\d{1,}/g,E=>{let B={$r:W=>[...Array(W)].map(()=>"r").join(""),$s:W=>[...Array(W)].map(()=>"s").join(""),$t:W=>[...Array(W)].map(()=>"t").join("")},K=E.slice(0,2),ae=Number.parseInt(E.slice(2),10);return B[K](ae)}).replace(/^(.*?)(t{8,})(.*)$/g,(E,B,K)=>w.substring(B.length,B.length+K.length)):w;if(x.length===8)return new Date(Number.parseInt(x,16)*1e3);if(x.length<10)throw Error("Stamp length invalid");let A=Number.parseInt(x.substring(x.length-1),16);return new Date(Number.parseInt(x.substring(A,A+8),16)*1e3)}),f(this,"setCounter",w=>{this.counter=w}),f(this,"validate",(w,k)=>{let x=k?this._normalizeDictionary(k):this.dict;return w.split("").every(A=>x.includes(A))});let C=u(u({},b),T);this.counter=0,this.debug=!1,this.dict=[],this.version=m;let{dictionary:I,shuffle:ce,length:G,counter:kn}=C;this.uuidLength=G,this.setDictionary(I,ce),this.setCounter(kn),this.debug=C.debug,this.log(this.dict),this.log(`Generator instantiated with Dictionary Size ${this.dictLength} and counter set to ${this.counter}`),this.log=this.log.bind(this),this.setDictionary=this.setDictionary.bind(this),this.setCounter=this.setCounter.bind(this),this.seq=this.seq.bind(this),this.sequentialUUID=this.sequentialUUID.bind(this),this.rnd=this.rnd.bind(this),this.randomUUID=this.randomUUID.bind(this),this.fmt=this.fmt.bind(this),this.formattedUUID=this.formattedUUID.bind(this),this.availableUUIDs=this.availableUUIDs.bind(this),this.approxMaxBeforeCollision=this.approxMaxBeforeCollision.bind(this),this.collisionProbability=this.collisionProbability.bind(this),this.uniqueness=this.uniqueness.bind(this),this.getVersion=this.getVersion.bind(this),this.stamp=this.stamp.bind(this),this.parseStamp=this.parseStamp.bind(this)}};f(v,"default",v);var ee=v;return g(p)})();t!==void 0&&(t.exports=n.default),typeof window<"u"&&(n=n.default)}))(),1),{randomUUID:po}=new sn.default({length:5}),{randomUUID:mo}=new sn.default({length:1,dictionary:"alpha"}),li=new Set("abeezee.abel.abhaya libre.aboreto.abril fatface.abyssinica sil.aclonica.acme.actor.adamina.adlam display.advent pro.afacad.afacad flux.agbalumo.agdasima.agu display.aguafina script.akatab.akaya kanadaka.akaya telivigala.akronim.akshar.aladin.alan sans.alata.alatsi.albert sans.aldrich.alef.alegreya.alegreya sans.alegreya sans sc.alegreya sc.aleo.alex brush.alexandria.alfa slab one.alice.alike.alike angular.alkalami.alkatra.allan.allerta.allerta stencil.allison.allura.almarai.almendra.almendra display.almendra sc.alumni sans.alumni sans collegiate one.alumni sans inline one.alumni sans pinstripe.alumni sans sc.amarante.amaranth.amatic sc.amethysta.amiko.amiri.amiri quran.amita.anaheim.ancizar sans.ancizar serif.andada pro.andika.anek bangla.anek devanagari.anek gujarati.anek gurmukhi.anek kannada.anek latin.anek malayalam.anek odia.anek tamil.anek telugu.angkor.annapurna sil.annie use your telescope.anonymous pro.anta.antic.antic didone.antic slab.anton.anton sc.antonio.anuphan.anybody.aoboshi one.ar one sans.arapey.arbutus.arbutus slab.architects daughter.archivo.archivo black.archivo narrow.are you serious.aref ruqaa.aref ruqaa ink.arima.arimo.arizonia.armata.arsenal.arsenal sc.artifika.arvo.arya.asap.asap condensed.asar.asimovian.asset.assistant.asta sans.astloch.asul.athiti.atkinson hyperlegible.atkinson hyperlegible mono.atkinson hyperlegible next.atma.atomic age.aubrey.audiowide.autour one.average.average sans.averia gruesa libre.averia libre.averia sans libre.averia serif libre.azeret mono.b612.b612 mono.babylonica.bacasime antique.bad script.badeen display.bagel fat one.bahiana.bahianita.bai jamjuree.bakbak one.ballet.baloo 2.baloo bhai 2.baloo bhaijaan 2.baloo bhaina 2.baloo chettan 2.baloo da 2.baloo paaji 2.baloo tamma 2.baloo tammudu 2.baloo thambi 2.balsamiq sans.balthazar.bangers.barlow.barlow condensed.barlow semi condensed.barriecito.barrio.basic.baskervville.baskervville sc.battambang.baumans.bayon.bbh sans bartle.bbh sans bogle.bbh sans hegarty.be vietnam pro.beau rivage.bebas neue.beiruti.belanosima.belgrano.bellefair.belleza.bellota.bellota text.benchnine.benne.bentham.berkshire swash.besley.beth ellen.bevan.bhutuka expanded one.big shoulders.big shoulders inline.big shoulders stencil.bigelow rules.bigshot one.bilbo.bilbo swash caps.biorhyme.biorhyme expanded.birthstone.birthstone bounce.biryani.bitcount.bitcount grid double.bitcount grid double ink.bitcount grid single.bitcount grid single ink.bitcount ink.bitcount prop double.bitcount prop double ink.bitcount prop single.bitcount prop single ink.bitcount single.bitcount single ink.bitter.biz udgothic.biz udmincho.biz udpgothic.biz udpmincho.black and white picture.black han sans.black ops one.blaka.blaka hollow.blaka ink.blinker.bodoni moda.bodoni moda sc.bokor.boldonse.bona nova.bona nova sc.bonbon.bonheur royale.boogaloo.borel.bowlby one.bowlby one sc.braah one.brawler.bree serif.bricolage grotesque.bruno ace.bruno ace sc.brygada 1918.bubblegum sans.bubbler one.buda.buenard.bungee.bungee hairline.bungee inline.bungee outline.bungee shade.bungee spice.bungee tint.butcherman.butterfly kids.bytesized.cabin.cabin condensed.cabin sketch.cactus classical serif.caesar dressing.cagliostro.cairo.cairo play.cal sans.caladea.calistoga.calligraffitti.cambay.cambo.candal.cantarell.cantata one.cantora one.caprasimo.capriola.caramel.carattere.cardo.carlito.carme.carrois gothic.carrois gothic sc.carter one.cascadia code.cascadia mono.castoro.castoro titling.catamaran.caudex.caveat.caveat brush.cedarville cursive.ceviche one.chakra petch.changa.changa one.chango.charis sil.charm.charmonman.chathura.chau philomene one.chela one.chelsea market.chenla.cherish.cherry bomb one.cherry cream soda.cherry swash.chewy.chicle.chilanka.chiron goround tc.chiron hei hk.chiron sung hk.chivo.chivo mono.chocolate classical sans.chokokutai.chonburi.cinzel.cinzel decorative.clicker script.climate crisis.coda.codystar.coiny.combo.comfortaa.comforter.comforter brush.comic neue.comic relief.coming soon.comme.commissioner.concert one.condiment.content.contrail one.convergence.cookie.copse.coral pixels.corben.corinthia.cormorant.cormorant garamond.cormorant infant.cormorant sc.cormorant unicase.cormorant upright.cossette texte.cossette titre.courgette.courier prime.cousine.coustard.covered by your grace.crafty girls.creepster.crete round.crimson pro.crimson text.croissant one.crushed.cuprum.cute font.cutive.cutive mono.dai banna sil.damion.dancing script.danfo.dangrek.darker grotesque.darumadrop one.david libre.dawning of a new day.days one.dekko.dela gothic one.delicious handrawn.delius.delius swash caps.delius unicase.della respira.denk one.devonshire.dhurjati.didact gothic.diphylleia.diplomata.diplomata sc.dm mono.dm sans.dm serif display.dm serif text.do hyeon.dokdo.domine.donegal one.dongle.doppio one.dorsa.dosis.dotgothic16.doto.dr sugiyama.duru sans.dynalight.dynapuff.eagle lake.east sea dokdo.eater.eb garamond.economica.eczar.edu au vic wa nt arrows.edu au vic wa nt dots.edu au vic wa nt guides.edu au vic wa nt hand.edu au vic wa nt pre.edu nsw act cursive.edu nsw act foundation.edu nsw act hand pre.edu qld beginner.edu qld hand.edu sa beginner.edu sa hand.edu tas beginner.edu vic wa nt beginner.edu vic wa nt hand.edu vic wa nt hand pre.el messiri.electrolize.elsie.elsie swash caps.emblema one.emilys candy.encode sans.encode sans condensed.encode sans expanded.encode sans sc.encode sans semi condensed.encode sans semi expanded.engagement.englebert.enriqueta.ephesis.epilogue.epunda sans.epunda slab.erica one.esteban.estonia.euphoria script.ewert.exile.exo.exo 2.expletus sans.explora.faculty glyphic.fahkwang.familjen grotesk.fanwood text.farro.farsan.fascinate.fascinate inline.faster one.fasthand.fauna one.faustina.feather.federant.federo.felipa.fenix.festive.figtree.finger paint.finlandica.fira code.fira mono.fira sans.fira sans condensed.fira sans extra condensed.fjalla one.fjord one.flamenco.flavors.fleur de leah.flow block.flow circular.flow rounded.foldit.fondamento.fontdiner swanky.forum.fragment mono.francois one.frank ruhl libre.fraunces.freckle face.fredericka the great.fredoka.freehand.freeman.fresca.frijole.fruktur.fugaz one.fuggles.funnel display.funnel sans.fustat.fuzzy bubbles.ga maamli.gabarito.gabriela.gaegu.gafata.gajraj one.galada.galdeano.galindo.gamja flower.gantari.gasoek one.gayathri.geist.geist mono.gelasio.gemunu libre.genos.gentium book plus.gentium plus.geo.geologica.georama.geostar.geostar fill.germania one.gfs didot.gfs neohellenic.gideon roman.gidole.gidugu.gilda display.girassol.give you glory.glass antiqua.glegoo.gloock.gloria hallelujah.glory.gluten.goblin one.gochi hand.goldman.golos text.google sans code.gorditas.gothic a1.gotu.goudy bookletter 1911.gowun batang.gowun dodum.graduate.grand hotel.grandiflora one.grandstander.grape nuts.gravitas one.great vibes.grechen fuemen.grenze.grenze gotisch.grey qo.griffy.gruppo.gudea.gugi.gulzar.gupter.gurajada.gwendolyn.habibi.hachi maru pop.hahmlet.halant.hammersmith one.hanalei.hanalei fill.handjet.handlee.hanken grotesk.hanuman.happy monkey.harmattan.headland one.hedvig letters sans.hedvig letters serif.heebo.henny penny.hepta slab.herr von muellerhoff.hi melody.hina mincho.hind.hind guntur.hind madurai.hind mysuru.hind siliguri.hind vadodara.holtwood one sc.homemade apple.homenaje.honk.host grotesk.hubballi.hubot sans.huninn.hurricane.iansui.ibarra real nova.ibm plex mono.ibm plex sans.ibm plex sans arabic.ibm plex sans condensed.ibm plex sans devanagari.ibm plex sans hebrew.ibm plex sans jp.ibm plex sans kr.ibm plex sans thai.ibm plex sans thai looped.ibm plex serif.iceberg.iceland.im fell double pica.im fell double pica sc.im fell dw pica.im fell dw pica sc.im fell english.im fell english sc.im fell french canon.im fell french canon sc.im fell great primer.im fell great primer sc.imbue.imperial script.imprima.inclusive sans.inconsolata.inder.indie flower.ingrid darling.inika.inknut antiqua.inria sans.inria serif.inspiration.instrument sans.instrument serif.intel one mono.inter.inter tight.irish grover.island moments.istok web.italiana.italianno.itim.jacquard 12.jacquard 12 charted.jacquard 24.jacquard 24 charted.jacquarda bastarda 9.jacquarda bastarda 9 charted.jacques francois.jacques francois shadow.jaini.jaini purva.jaldi.jaro.jersey 10.jersey 10 charted.jersey 15.jersey 15 charted.jersey 20.jersey 20 charted.jersey 25.jersey 25 charted.jetbrains mono.jim nightshade.joan.jockey one.jolly lodger.jomhuria.jomolhari.josefin sans.josefin slab.jost.joti one.jua.judson.julee.julius sans one.junge.jura.just another hand.just me again down here.k2d.kablammo.kadwa.kaisei decol.kaisei harunoumi.kaisei opti.kaisei tokumin.kalam.kalnia.kalnia glaze.kameron.kanchenjunga.kanit.kantumruy pro.kapakana.karantina.karla.karla tamil inclined.karla tamil upright.karma.katibeh.kaushan script.kavivanar.kavoon.kay pho du.kdam thmor pro.keania one.kelly slab.kenia.khand.khmer.khula.kings.kirang haerang.kite one.kiwi maru.klee one.knewave.kodchasan.kode mono.koh santepheap.koho.kolker brush.konkhmer sleokchher.kosugi.kosugi maru.kotta one.koulen.kranky.kreon.kristi.krona one.krub.kufam.kulim park.kumar one.kumar one outline.kumbh sans.kurale.la belle aurore.labrada.lacquer.laila.lakki reddy.lalezar.lancelot.langar.lateef.lato.lavishly yours.league gothic.league script.league spartan.leckerli one.ledger.lekton.lemon.lemonada.lexend.lexend deca.lexend exa.lexend giga.lexend mega.lexend peta.lexend tera.lexend zetta.libertinus keyboard.libertinus math.libertinus mono.libertinus sans.libertinus serif.libertinus serif display.libre barcode 128.libre barcode 128 text.libre barcode 39.libre barcode 39 extended.libre barcode 39 extended text.libre barcode 39 text.libre barcode ean13 text.libre baskerville.libre bodoni.libre caslon display.libre caslon text.libre franklin.licorice.life savers.lilita one.lily script one.limelight.linden hill.linefont.lisu bosa.liter.literata.liu jian mao cao.livvic.lobster.lobster two.londrina outline.londrina shadow.londrina sketch.londrina solid.long cang.lora.love light.love ya like a sister.loved by the king.lovers quarrel.lucide.luckiest guy.lugrasimo.lumanosimo.lunasima.lusitana.lustria.luxurious roman.luxurious script.lxgw marker gothic.lxgw wenkai mono tc.lxgw wenkai tc.m plus 1.m plus 1 code.m plus 1p.m plus 2.m plus code latin.m plus rounded 1c.ma shan zheng.macondo.macondo swash caps.mada.madimi one.magra.maiden orange.maitree.major mono display.mako.mali.mallanna.maname.mandali.manjari.manrope.mansalva.manuale.manufacturing consent.marcellus.marcellus sc.marck script.margarine.marhey.markazi text.marko one.marmelad.martel.martel sans.martian mono.marvel.matangi.mate.mate sc.matemasie.material icons.material icons outlined.material icons round.material icons sharp.material icons two tone.material symbols.material symbols outlined.material symbols rounded.material symbols sharp.maven pro.mclaren.mea culpa.meddon.medievalsharp.medula one.meera inimai.megrim.meie script.menbere.meow script.merienda.merriweather.merriweather sans.metal.metal mania.metamorphous.metrophobic.michroma.micro 5.micro 5 charted.milonga.miltonian.miltonian tattoo.mina.mingzat.miniver.miriam libre.mirza.miss fajardose.mitr.mochiy pop one.mochiy pop p one.modak.modern antiqua.moderustic.mogra.mohave.moirai one.molengo.molle.mona sans.monda.monofett.monomakh.monomaniac one.monoton.monsieur la doulaise.montaga.montagu slab.montecarlo.montez.montserrat.montserrat alternates.montserrat underline.moo lah lah.mooli.moon dance.moul.moulpali.mountains of christmas.mouse memoirs.mozilla headline.mozilla text.mr bedfort.mr dafoe.mr de haviland.mrs saint delafield.mrs sheppards.ms madi.mukta.mukta mahee.mukta malar.mukta vaani.mulish.murecho.museomoderno.my soul.mynerve.mystery quest.nabla.namdhinggo.nanum brush script.nanum gothic.nanum gothic coding.nanum myeongjo.nanum pen script.narnoor.nata sans.national park.neonderthaw.nerko one.neucha.neuton.new amsterdam.new rocker.new tegomin.news cycle.newsreader.niconne.niramit.nixie one.nobile.nokora.norican.nosifer.notable.nothing you could do.noticia text.noto color emoji.noto emoji.noto kufi arabic.noto music.noto naskh arabic.noto nastaliq urdu.noto rashi hebrew.noto sans.noto sans adlam.noto sans adlam unjoined.noto sans anatolian hieroglyphs.noto sans arabic.noto sans armenian.noto sans avestan.noto sans balinese.noto sans bamum.noto sans bassa vah.noto sans batak.noto sans bengali.noto sans bhaiksuki.noto sans brahmi.noto sans buginese.noto sans buhid.noto sans canadian aboriginal.noto sans carian.noto sans caucasian albanian.noto sans chakma.noto sans cham.noto sans cherokee.noto sans chorasmian.noto sans coptic.noto sans cuneiform.noto sans cypriot.noto sans cypro minoan.noto sans deseret.noto sans devanagari.noto sans display.noto sans duployan.noto sans egyptian hieroglyphs.noto sans elbasan.noto sans elymaic.noto sans ethiopic.noto sans georgian.noto sans glagolitic.noto sans gothic.noto sans grantha.noto sans gujarati.noto sans gunjala gondi.noto sans gurmukhi.noto sans hanifi rohingya.noto sans hanunoo.noto sans hatran.noto sans hebrew.noto sans hk.noto sans imperial aramaic.noto sans indic siyaq numbers.noto sans inscriptional pahlavi.noto sans inscriptional parthian.noto sans javanese.noto sans jp.noto sans kaithi.noto sans kannada.noto sans kawi.noto sans kayah li.noto sans kharoshthi.noto sans khmer.noto sans khojki.noto sans khudawadi.noto sans kr.noto sans lao.noto sans lao looped.noto sans lepcha.noto sans limbu.noto sans linear a.noto sans linear b.noto sans lisu.noto sans lycian.noto sans lydian.noto sans mahajani.noto sans malayalam.noto sans mandaic.noto sans manichaean.noto sans marchen.noto sans masaram gondi.noto sans math.noto sans mayan numerals.noto sans medefaidrin.noto sans meetei mayek.noto sans mende kikakui.noto sans meroitic.noto sans miao.noto sans modi.noto sans mongolian.noto sans mono.noto sans mro.noto sans multani.noto sans myanmar.noto sans nabataean.noto sans nag mundari.noto sans nandinagari.noto sans new tai lue.noto sans newa.noto sans nko.noto sans nko unjoined.noto sans nushu.noto sans ogham.noto sans ol chiki.noto sans old hungarian.noto sans old italic.noto sans old north arabian.noto sans old permic.noto sans old persian.noto sans old sogdian.noto sans old south arabian.noto sans old turkic.noto sans oriya.noto sans osage.noto sans osmanya.noto sans pahawh hmong.noto sans palmyrene.noto sans pau cin hau.noto sans phagspa.noto sans phoenician.noto sans psalter pahlavi.noto sans rejang.noto sans runic.noto sans samaritan.noto sans saurashtra.noto sans sc.noto sans sharada.noto sans shavian.noto sans siddham.noto sans signwriting.noto sans sinhala.noto sans sogdian.noto sans sora sompeng.noto sans soyombo.noto sans sundanese.noto sans sunuwar.noto sans syloti nagri.noto sans symbols.noto sans symbols 2.noto sans syriac.noto sans syriac eastern.noto sans tagalog.noto sans tagbanwa.noto sans tai le.noto sans tai tham.noto sans tai viet.noto sans takri.noto sans tamil.noto sans tamil supplement.noto sans tangsa.noto sans tc.noto sans telugu.noto sans thaana.noto sans thai.noto sans thai looped.noto sans tifinagh.noto sans tirhuta.noto sans ugaritic.noto sans vai.noto sans vithkuqi.noto sans wancho.noto sans warang citi.noto sans yi.noto sans zanabazar square.noto serif.noto serif ahom.noto serif armenian.noto serif balinese.noto serif bengali.noto serif devanagari.noto serif display.noto serif dives akuru.noto serif dogra.noto serif ethiopic.noto serif georgian.noto serif grantha.noto serif gujarati.noto serif gurmukhi.noto serif hebrew.noto serif hentaigana.noto serif hk.noto serif jp.noto serif kannada.noto serif khitan small script.noto serif khmer.noto serif khojki.noto serif kr.noto serif lao.noto serif makasar.noto serif malayalam.noto serif myanmar.noto serif np hmong.noto serif old uyghur.noto serif oriya.noto serif ottoman siyaq.noto serif sc.noto serif sinhala.noto serif tamil.noto serif tangut.noto serif tc.noto serif telugu.noto serif thai.noto serif tibetan.noto serif todhri.noto serif toto.noto serif vithkuqi.noto serif yezidi.noto traditional nushu.noto znamenny musical notation.nova cut.nova flat.nova mono.nova oval.nova round.nova script.nova slim.nova square.ntr.numans.nunito.nunito sans.nuosu sil.odibee sans.odor mean chey.offside.oi.ojuju.old standard tt.oldenburg.ole.oleo script.oleo script swash caps.onest.oooh baby.open sans.oranienbaum.orbit.orbitron.oregano.orelega one.orienta.original surfer.oswald.outfit.over the rainbow.overlock.overlock sc.overpass.overpass mono.ovo.oxanium.oxygen.oxygen mono.pacifico.padauk.padyakke expanded one.palanquin.palanquin dark.palette mosaic.pangolin.paprika.parastoo.parisienne.parkinsans.passero one.passion one.passions conflict.pathway extreme.pathway gothic one.patrick hand.patrick hand sc.pattaya.patua one.pavanam.paytone one.peddana.peralta.permanent marker.petemoss.petit formal script.petrona.phetsarath.philosopher.phosphor.phudu.piazzolla.piedra.pinyon script.pirata one.pixelify sans.plaster.platypi.play.playball.playfair.playfair display.playfair display sc.playpen sans.playpen sans arabic.playpen sans deva.playpen sans hebrew.playpen sans thai.playwrite ar.playwrite ar guides.playwrite at.playwrite at guides.playwrite au nsw.playwrite au nsw guides.playwrite au qld.playwrite au qld guides.playwrite au sa.playwrite au sa guides.playwrite au tas.playwrite au tas guides.playwrite au vic.playwrite au vic guides.playwrite be vlg.playwrite be vlg guides.playwrite be wal.playwrite be wal guides.playwrite br.playwrite br guides.playwrite ca.playwrite ca guides.playwrite cl.playwrite cl guides.playwrite co.playwrite co guides.playwrite cu.playwrite cu guides.playwrite cz.playwrite cz guides.playwrite de grund.playwrite de grund guides.playwrite de la.playwrite de la guides.playwrite de sas.playwrite de sas guides.playwrite de va.playwrite de va guides.playwrite dk loopet.playwrite dk loopet guides.playwrite dk uloopet.playwrite dk uloopet guides.playwrite es.playwrite es deco.playwrite es deco guides.playwrite es guides.playwrite fr moderne.playwrite fr moderne guides.playwrite fr trad.playwrite fr trad guides.playwrite gb j.playwrite gb j guides.playwrite gb s.playwrite gb s guides.playwrite hr.playwrite hr guides.playwrite hr lijeva.playwrite hr lijeva guides.playwrite hu.playwrite hu guides.playwrite id.playwrite id guides.playwrite ie.playwrite ie guides.playwrite in.playwrite in guides.playwrite is.playwrite is guides.playwrite it moderna.playwrite it moderna guides.playwrite it trad.playwrite it trad guides.playwrite mx.playwrite mx guides.playwrite ng modern.playwrite ng modern guides.playwrite nl.playwrite nl guides.playwrite no.playwrite no guides.playwrite nz.playwrite nz guides.playwrite pe.playwrite pe guides.playwrite pl.playwrite pl guides.playwrite pt.playwrite pt guides.playwrite ro.playwrite ro guides.playwrite sk.playwrite sk guides.playwrite tz.playwrite tz guides.playwrite us modern.playwrite us modern guides.playwrite us trad.playwrite us trad guides.playwrite vn.playwrite vn guides.playwrite za.playwrite za guides.plus jakarta sans.pochaevsk.podkova.poetsen one.poiret one.poller one.poltawski nowy.poly.pompiere.ponnala.ponomar.pontano sans.poor story.poppins.port lligat sans.port lligat slab.potta one.pragati narrow.praise.prata.preahvihear.press start 2p.pridi.princess sofia.prociono.prompt.prosto one.protest guerrilla.protest revolution.protest riot.protest strike.proza libre.pt mono.pt sans.pt sans caption.pt sans narrow.pt serif.pt serif caption.public sans.puppies play.puritan.purple purse.qahiri.quando.quantico.quattrocento.quattrocento sans.questrial.quicksand.quintessential.qwigley.qwitcher grypen.racing sans one.radio canada.radio canada big.radley.rajdhani.rakkas.raleway.raleway dots.ramabhadra.ramaraja.rambla.rammetto one.rampart one.ranchers.rancho.ranga.rasa.rationale.ravi prakash.readex pro.recursive.red hat display.red hat mono.red hat text.red rose.redacted.redacted script.reddit mono.reddit sans.reddit sans condensed.redressed.reem kufi.reem kufi fun.reem kufi ink.reenie beanie.reggae one.rem.rethink sans.revalia.rhodium libre.ribeye.ribeye marrow.righteous.risque.road rage.roboto.roboto condensed.roboto flex.roboto mono.roboto serif.roboto slab.rochester.rock 3d.rock salt.rocknroll one.rokkitt.romanesco.ropa sans.rosario.rosarivo.rouge script.rowdies.rozha one.rubik.rubik 80s fade.rubik beastly.rubik broken fax.rubik bubbles.rubik burned.rubik dirt.rubik distressed.rubik doodle shadow.rubik doodle triangles.rubik gemstones.rubik glitch.rubik glitch pop.rubik iso.rubik lines.rubik maps.rubik marker hatch.rubik maze.rubik microbe.rubik mono one.rubik moonrocks.rubik pixels.rubik puddles.rubik scribble.rubik spray paint.rubik storm.rubik vinyl.rubik wet paint.ruda.rufina.ruge boogie.ruluko.rum raisin.ruslan display.russo one.ruthie.ruwudu.rye.sacramento.sahitya.sail.saira.saira condensed.saira extra condensed.saira semi condensed.saira stencil one.salsa.sanchez.sancreek.sankofa display.sansation.sansita.sansita swashed.sarabun.sarala.sarina.sarpanch.sassy frass.satisfy.savate.sawarabi gothic.sawarabi mincho.scada.scheherazade new.schibsted grotesk.schoolbell.scope one.seaweed script.secular one.sedan.sedan sc.sedgwick ave.sedgwick ave display.sen.send flowers.sevillana.seymour one.shadows into light.shadows into light two.shafarik.shalimar.shantell sans.shanti.share.share tech.share tech mono.shippori antique.shippori antique b1.shippori mincho.shippori mincho b1.shizuru.shojumaru.short stack.shrikhand.siemreap.sigmar.sigmar one.signika.signika negative.silkscreen.simonetta.single day.sintony.sirin stencil.sirivennela.six caps.sixtyfour.sixtyfour convergence.skranji.slabo 13px.slabo 27px.slackey.slackside one.smokum.smooch.smooch sans.smythe.sniglet.snippet.snowburst one.sofadi one.sofia.sofia sans.sofia sans condensed.sofia sans extra condensed.sofia sans semi condensed.solitreo.solway.sometype mono.song myung.sono.sonsie one.sora.sorts mill goudy.sour gummy.source code pro.source sans 3.source serif 4.space grotesk.space mono.special elite.special gothic.special gothic condensed one.special gothic expanded one.spectral.spectral sc.spicy rice.spinnaker.spirax.splash.spline sans.spline sans mono.squada one.square peg.sree krushnadevaraya.sriracha.srisakdi.staatliches.stalemate.stalinist one.stardos stencil.stick.stick no bills.stint ultra condensed.stint ultra expanded.stix two text.stoke.story script.strait.style script.stylish.sue ellen francisco.suez one.sulphur point.sumana.sunflower.sunshiney.supermercado one.sura.suranna.suravaram.suse.suse mono.suwannaphum.swanky and moo moo.syncopate.syne.syne mono.syne tactile.tac one.tagesschrift.tai heritage pro.tajawal.tangerine.tapestry.taprom.tasa explorer.tasa orbiter.tauri.taviraj.teachers.teko.tektur.telex.tenali ramakrishna.tenor sans.text me one.texturina.thasadith.the girl next door.the nautigal.tienne.tiktok sans.tillana.tilt neon.tilt prism.tilt warp.timmana.tinos.tiny5.tiro bangla.tiro devanagari hindi.tiro devanagari marathi.tiro devanagari sanskrit.tiro gurmukhi.tiro kannada.tiro tamil.tiro telugu.tirra.titan one.titillium web.tomorrow.tourney.trade winds.train one.triodion.trirong.trispace.trocchi.trochut.truculenta.trykker.tsukimi rounded.tuffy.tulpen one.turret road.twinkle star.ubuntu.ubuntu condensed.ubuntu mono.ubuntu sans.ubuntu sans mono.uchen.ultra.unbounded.uncial antiqua.underdog.unica one.unifrakturcook.unifrakturmaguntia.unkempt.unlock.unna.uoqmunthenkhung.updock.urbanist.vampiro one.varela.varela round.varta.vast shadow.vazirmatn.vend sans.vesper libre.viaoda libre.vibes.vibur.victor mono.vidaloka.viga.vina sans.voces.volkhov.vollkorn.vollkorn sc.voltaire.vt323.vujahday script.waiting for the sunrise.wallpoet.walter turncoat.warnes.water brush.waterfall.wavefont.wdxl lubrifont jp n.wdxl lubrifont sc.wdxl lubrifont tc.wellfleet.wendy one.whisper.windsong.winky rough.winky sans.wire one.wittgenstein.wix madefor display.wix madefor text.work sans.workbench.xanh mono.yaldevi.yanone kaffeesatz.yantramanav.yarndings 12.yarndings 12 charted.yarndings 20.yarndings 20 charted.yatra one.yellowtail.yeon sung.yeseva one.yesteryear.yomogi.young serif.yrsa.ysabeau.ysabeau infant.ysabeau office.ysabeau sc.yuji boku.yuji hentaigana akari.yuji hentaigana akebono.yuji mai.yuji syuku.yusei magic.zain.zalando sans.zalando sans expanded.zalando sans semiexpanded.zcool kuaile.zcool qingke huangyou.zcool xiaowei.zen antique.zen antique soft.zen dots.zen kaku gothic antique.zen kaku gothic new.zen kurenaido.zen loop.zen maru gothic.zen old mincho.zen tokyo zoo.zeyada.zhi mang xing.zilla slab.zilla slab highlight".split("."));function ci(e){return li.has(e.trim().toLowerCase())}function se(e,t){t(e);for(let n of e.children??[])se(n,t)}function ui(e){try{let t=new URL(e).pathname.match(/\/video\/(\d+)/)?.[1];return t?`https://vimeo.com/api/oembed.json?url=${encodeURIComponent(`https://vimeo.com/${t}`)}`:void 0}catch{return}}async function hi(e,t,n=6){let r=[];se(e.root,o=>{o.embedSrc&&!o.imageSrc&&r.push(o)});let i=0;await Promise.all(Array.from({length:Math.min(n,r.length)},async()=>{for(;i<r.length;){let o=r[i++],s=await t(o.embedSrc);s&&(o.imageSrc=s)}}))}var an=2048;function Ye(e){let t=e.slice(0,an).replace(/^\uFEFF/,"").trimStart();for(;;)if(t.startsWith("<?")){let n=t.indexOf("?>");if(n<0)return!1;t=t.slice(n+2).trimStart()}else if(t.startsWith("<!--")){let n=t.indexOf("-->");if(n<0)return!1;t=t.slice(n+3).trimStart()}else if(/^<!doctype/i.test(t)){let n=t.indexOf(">");if(n<0)return!1;t=t.slice(n+1).trimStart()}else break;return/^<svg[\s/>]/i.test(t)}function He(e){return Ye(new TextDecoder().decode(e.subarray(0,Math.min(e.length,an))))}function di(e){se(e.root,t=>{if(!t.imageSrc?.startsWith("data:")||t.svgSource||!Vt(t.imageSrc))return;let n=Xt(t.imageSrc);n&&Ye(n)&&(t.svgSource=n)})}async function fi(e,t,n=6){let r=new Map;se(e.root,s=>{if(s.maskSrc&&!s.svgSource){let a=r.get(s.maskSrc);a?a.push(s):r.set(s.maskSrc,[s])}});let i=[...r],o=0;await Promise.all(Array.from({length:Math.min(n,i.length)},async()=>{for(;o<i.length;){let[s,a]=i[o++],l=await t(s);if(!(!l||!Ye(l)))for(let c of a)c.svgSource=l,delete c.captureRect,delete c.rasterize}}))}var pi=`"use strict";
(() => {
  // src/component-name-source.ts
  var isUserName = (name) => typeof name === "string" && name.length > 1 && name[0] === name[0].toUpperCase() && !name.endsWith("Provider") && !name.endsWith("Context") && !/^(Suspense|Fragment|StrictMode|Profiler|SuspenseList|Anonymous)$/.test(
    name
  ) && !/^[_$]/.test(name);
  var nameOf = (o) => {
    if (isUserName(o.displayName)) return o.displayName;
    if (isUserName(o.name)) return o.name;
    return null;
  };
  var fromFiberType = (type) => {
    if (typeof type === "function") {
      return nameOf(type);
    }
    if (type && typeof type === "object") {
      const obj = type;
      if (isUserName(obj.displayName)) return obj.displayName;
      const inner = obj.render ?? obj.type;
      if (typeof inner === "function") {
        return nameOf(inner);
      }
    }
    return null;
  };
  function detectComponentName(element) {
    const reactKey = Object.keys(element).find(
      (k) => k.startsWith("__reactFiber$") || k.startsWith("__reactInternalInstance$")
    );
    if (reactKey) {
      let fiber = Reflect.get(element, reactKey);
      for (let depth = 0; fiber && depth < 60; depth++) {
        const name = fromFiberType(fiber.elementType ?? fiber.type);
        if (name) return name;
        fiber = fiber.return;
      }
    }
    for (let el = element; el; el = el.parentElement) {
      const comp = Reflect.get(el, "__vueParentComponent");
      if (comp && typeof comp === "object") {
        for (let c = comp; c; c = c.parent ?? null) {
          const name = c.type?.__name ?? c.type?.name;
          if (isUserName(name)) return name;
        }
        break;
      }
    }
    for (let el = element; el; el = el.parentElement) {
      const meta = Reflect.get(el, "__svelte_meta");
      if (meta && typeof meta === "object") {
        for (let m = meta.parent; m && typeof m === "object"; m = m.parent ?? null) {
          if (isUserName(m.componentTag)) return m.componentTag;
        }
        break;
      }
    }
    return null;
  }
  var ComponentNameResolver = class {
    constructor() {
      // Fiber/instance walks are cheap but can run per element on hot paths \u2014
      // memoize so repeated lookups don't re-crawl the tree.
      this.cache = /* @__PURE__ */ new WeakMap();
    }
    resolve(element) {
      let name = this.cache.get(element);
      if (name === void 0) {
        name = detectComponentName(element);
        this.cache.set(element, name);
      }
      return name;
    }
  };

  // src/dom-agent-export.ts
  function exportDomForAgent(config, resolver, pickedElement) {
    const kind = config.kind;
    const STYLE_KEYS = config.styleKeys;
    const componentNameFor = (el) => resolver?.resolve(el) ?? null;
    function componentBoundaryName(el) {
      const name = componentNameFor(el);
      if (!name) return null;
      const parent = el.parentElement;
      if (parent && componentNameFor(parent) === name) return null;
      return name;
    }
    const picked = pickedElement ?? null;
    const wholePage = !picked?.isConnected || picked === document.body || picked === document.documentElement;
    const element = wholePage ? document.body : picked;
    if (!element?.isConnected) {
      return null;
    }
    if (kind === "element" && wholePage) {
      return null;
    }
    const KEEP_ATTRS = /* @__PURE__ */ new Set([
      "id",
      "class",
      "href",
      "src",
      "alt",
      "role",
      "type",
      "name",
      "placeholder"
    ]);
    const VOID_TAGS = /* @__PURE__ */ new Set([
      "area",
      "base",
      "br",
      "col",
      "embed",
      "hr",
      "img",
      "input",
      "link",
      "meta",
      "param",
      "source",
      "track",
      "wbr"
    ]);
    const SKIP_TAGS = /* @__PURE__ */ new Set([
      "script",
      "style",
      "noscript",
      "link",
      "meta",
      "template"
    ]);
    const NOISE = /* @__PURE__ */ new Set([
      "",
      "none",
      "normal",
      "auto",
      "rgba(0, 0, 0, 0)",
      "transparent",
      "0px",
      "0%",
      "0s",
      "matrix(1, 0, 0, 1, 0, 0)"
    ]);
    const MAX_NODES = 300;
    const MAX_CHARS = 1e5;
    function describe2(el) {
      let label = el.tagName.toLowerCase();
      if (el.id) label += \`#\${el.id}\`;
      const classAttr = el.getAttribute?.("class");
      if (classAttr) {
        const classes = classAttr.trim().split(/\\s+/);
        for (let i = 0; i < classes.length && i < 2; i++) {
          if (classes[i]) label += \`.\${classes[i]}\`;
        }
      }
      return label.length > 48 ? \`\${label.slice(0, 48)}\\u2026\` : label;
    }
    function buildPath(el) {
      const chain = [];
      let cur = el;
      while (cur && cur !== document.documentElement) {
        const component = componentBoundaryName(cur);
        chain.unshift(
          component ? \`\${component} \\xB7 \${describe2(cur)}\` : describe2(cur)
        );
        cur = cur.parentElement;
      }
      return chain.join(" > ");
    }
    function escapeAttr(value) {
      return value.replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
    }
    function escapeText(value) {
      return value.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
    }
    function ownText(el) {
      let text = "";
      for (let i = 0; i < el.childNodes.length; i++) {
        const child = el.childNodes[i];
        if (child.nodeType === Node.TEXT_NODE) {
          text += child.textContent ?? "";
        }
      }
      return text.replace(/\\s+/g, " ").trim();
    }
    function serializeShallow(el) {
      const tag = el.tagName.toLowerCase();
      const attrs = [];
      for (let i = 0; i < el.attributes.length; i++) {
        const attr = el.attributes[i];
        if (!KEEP_ATTRS.has(attr.name) && !attr.name.startsWith("aria-")) {
          continue;
        }
        attrs.push(\`\${attr.name}="\${escapeAttr(attr.value)}"\`);
      }
      const attrStr = attrs.length > 0 ? \` \${attrs.join(" ")}\` : "";
      if (VOID_TAGS.has(tag)) {
        return \`<\${tag}\${attrStr}>\`;
      }
      let text = ownText(el);
      if (text.length > 500) {
        text = \`\${text.slice(0, 500)}\\u2026\`;
      }
      if (text) {
        return \`<\${tag}\${attrStr}>\${escapeText(text)}</\${tag}>\`;
      }
      return \`<\${tag}\${attrStr}></\${tag}>\`;
    }
    function toKebab(key) {
      const kebab = key.replace(/[A-Z]/g, (m) => \`-\${m.toLowerCase()}\`);
      return key.startsWith("webkit") ? \`-\${kebab}\` : kebab;
    }
    function isNoise(value) {
      if (NOISE.has(value)) return true;
      if (/^rgba?\\(\\s*0\\s*,\\s*0\\s*,\\s*0\\s*,\\s*0\\s*\\)$/.test(value)) return true;
      return false;
    }
    const defaultCache = /* @__PURE__ */ new Map();
    function defaultsFor(tag) {
      let cached = defaultCache.get(tag);
      if (cached) return cached;
      const probe = document.createElement(tag);
      probe.setAttribute("data-pencil-agent-export", "");
      probe.style.cssText = "position:absolute;left:-99999px;top:0;visibility:hidden;pointer-events:none;";
      document.documentElement.appendChild(probe);
      cached = getComputedStyle(probe);
      defaultCache.set(tag, cached);
      return cached;
    }
    function styleDeclarations(el) {
      const tag = el.tagName.toLowerCase();
      const cs = getComputedStyle(el);
      const defaults = defaultsFor(tag);
      const parts = [];
      for (const key of STYLE_KEYS) {
        const value = String(Reflect.get(cs, key) ?? "");
        if (!value || isNoise(value)) continue;
        const fallback = String(Reflect.get(defaults, key) ?? "");
        if (value === fallback) continue;
        parts.push(\`\${toKebab(key)}: \${value}\`);
      }
      return parts.join("; ");
    }
    function openingTag(el, style) {
      const tag = el.tagName.toLowerCase();
      const attrs = [];
      const component = componentBoundaryName(el);
      if (component) {
        attrs.push(\`data-component="\${escapeAttr(component)}"\`);
      }
      for (let i = 0; i < el.attributes.length; i++) {
        const attr = el.attributes[i];
        if (attr.name === "style") continue;
        if (!KEEP_ATTRS.has(attr.name) && !attr.name.startsWith("aria-")) {
          continue;
        }
        attrs.push(\`\${attr.name}="\${escapeAttr(attr.value)}"\`);
      }
      if (style) {
        attrs.push(\`style="\${escapeAttr(style)}"\`);
      }
      const attrStr = attrs.length > 0 ? \` \${attrs.join(" ")}\` : "";
      return \`<\${tag}\${attrStr}>\`;
    }
    function serializeStyledTree(root) {
      let nodes = 0;
      let truncated = false;
      const chunks = [];
      function walk(el, depth) {
        if (truncated) return;
        const tag = el.tagName.toLowerCase();
        if (SKIP_TAGS.has(tag) || el.hasAttribute("data-pencil-picker") || el.hasAttribute("data-pencil-agent")) {
          return;
        }
        if (nodes >= MAX_NODES) {
          truncated = true;
          chunks.push(\`<!-- truncated: node limit reached -->\`);
          return;
        }
        nodes++;
        const style = styleDeclarations(el);
        if (VOID_TAGS.has(tag)) {
          chunks.push(openingTag(el, style).replace(/>$/, " />"));
          return;
        }
        chunks.push(openingTag(el, style));
        for (let i = 0; i < el.childNodes.length; i++) {
          if (truncated) break;
          const child = el.childNodes[i];
          if (child.nodeType === Node.TEXT_NODE) {
            const text = (child.textContent ?? "").replace(/\\s+/g, " ");
            if (text.trim()) {
              chunks.push(escapeText(text));
            }
          } else if (child.nodeType === Node.ELEMENT_NODE) {
            walk(child, depth + 1);
          }
        }
        chunks.push(\`</\${tag}>\`);
      }
      try {
        walk(root, 0);
      } finally {
        document.querySelectorAll("[data-pencil-agent-export]").forEach((probe) => {
          probe.remove();
        });
        defaultCache.clear();
      }
      let html = chunks.join("");
      if (html.length > MAX_CHARS) {
        html = \`\${html.slice(0, MAX_CHARS)}
<!-- truncated: size limit reached -->\`;
      }
      return html;
    }
    if (kind === "styled-tree") {
      const html = serializeStyledTree(element);
      return \`Styled tree for \${describe2(element)}:
\${html}\`;
    }
    const rect = element.getBoundingClientRect();
    const top = Math.round(rect.top);
    const left = Math.round(rect.left);
    const width = Math.round(rect.width);
    const height = Math.round(rect.height);
    const elementComponent = componentNameFor(element);
    return [
      \`DOM Path: \${buildPath(element)}\`,
      ...elementComponent ? [\`Component: \${elementComponent}\`] : [],
      \`Position: top=\${top}px, left=\${left}px, width=\${width}px, height=\${height}px\`,
      \`HTML Element: \${serializeShallow(element)}\`
    ].join("\\n");
  }

  // ../shared/dist/esm/agent-cursor.js
  var AGENT_CURSOR_SVG_PATH = "M4.037 4.688a.495.495 0 0 1 .651-.651l16 6.5a.5.5 0 0 1-.063.947l-6.124 1.58a2 2 0 0 0-1.438 1.435l-1.579 6.126a.5.5 0 0 1-.947.063z";
  var AGENT_CURSOR_VIEWBOX = 24;
  var AGENT_PRESENCE_COLOR = "#607dff";
  var AGENT_CURSOR_OUTLINE_COLOR = "#ffffff";
  var AGENT_CURSOR_SHADOW_COLOR = "#000000d9";
  var AGENT_CURSOR_LABEL_SHADOW_COLOR = "#00000040";
  var AGENT_CURSOR_FONT_FAMILY = "Inter";
  var AGENT_CURSOR_FONT_WEIGHT = "500";
  var FADE_IN_DURATION = 200;
  var FADE_DELAY = 5e3;
  var FADE_DURATION = 1500;
  var FADE_TOTAL = FADE_DELAY + FADE_DURATION;
  var MOTION_DECAY = 2.5;
  var WOBBLE_AMPLITUDE = 4;
  var WOBBLE_SPEED_X = 3e-3;
  var WOBBLE_SPEED_Y = 23e-4;
  var WOBBLE_REST_DELAY = 250;
  var WOBBLE_FADE_DECAY = 3;
  var MAX_STEP_SECONDS = 0.1;
  var clamp01 = (value) => Math.min(Math.max(value, 0), 1);
  var easeOutCubic = (t) => 1 - (1 - t) ** 3;
  var expDecay = (a, b, decay, deltaTime) => b + (a - b) * Math.exp(-decay * deltaTime);
  var AgentCursorMotion = class {
    constructor(now) {
      this.currentX = 0;
      this.currentY = 0;
      this.targetX = 0;
      this.targetY = 0;
      this.appearTime = 0;
      this.motionDecay = MOTION_DECAY;
      this.wobbleAmount = 0;
      this.wobblePhase = Math.random() * Math.PI * 2;
      this.lastActivityTime = now;
    }
    isFadedOut(now) {
      return this.appearTime === 0 || now - this.lastActivityTime > FADE_TOTAL;
    }
    isRetired(now, active) {
      return !active && this.appearTime !== 0 && now - this.lastActivityTime > FADE_TOTAL;
    }
    /** Returns true when the cursor had to reappear rather than travel. */
    activate(targetX, targetY, now) {
      const wasFadedOut = this.isFadedOut(now);
      this.targetX = targetX;
      this.targetY = targetY;
      this.lastActivityTime = now;
      if (wasFadedOut) {
        this.currentX = targetX;
        this.currentY = targetY;
        this.appearTime = now;
      }
      return wasFadedOut;
    }
    opacity(now, active) {
      const sinceAppear = now - this.appearTime;
      const sinceActivity = active ? 0 : now - this.lastActivityTime;
      if (sinceAppear < FADE_IN_DURATION) {
        return easeOutCubic(clamp01(sinceAppear / FADE_IN_DURATION));
      }
      if (sinceActivity > FADE_DELAY) {
        return 1 - easeOutCubic(clamp01((sinceActivity - FADE_DELAY) / FADE_DURATION));
      }
      return 1;
    }
    advance(deltaSeconds, now) {
      const dt = Math.min(MAX_STEP_SECONDS, Math.max(0, deltaSeconds));
      this.currentX = expDecay(this.currentX, this.targetX, this.motionDecay, dt);
      this.currentY = expDecay(this.currentY, this.targetY, this.motionDecay, dt);
      const resting = now - this.lastActivityTime > WOBBLE_REST_DELAY ? 1 : 0;
      this.wobbleAmount = expDecay(this.wobbleAmount, resting, WOBBLE_FADE_DECAY, dt);
    }
    wobble(now, enabled) {
      if (!enabled) {
        return { x: 0, y: 0 };
      }
      const amplitude = WOBBLE_AMPLITUDE * this.wobbleAmount;
      return {
        x: Math.cos(now * WOBBLE_SPEED_X + this.wobblePhase) * amplitude,
        y: Math.sin(now * WOBBLE_SPEED_Y + this.wobblePhase) * amplitude
      };
    }
    /** Biased toward the middle so repeated reads of one element do not stack. */
    static pickTarget(bounds) {
      const triangular = () => (Math.random() + Math.random()) * 0.5;
      return {
        x: bounds.x + bounds.width * triangular(),
        y: bounds.y + bounds.height * triangular()
      };
    }
  };

  // ../shared/dist/esm/agent-flash.js
  function getAgentFlashTiming(options) {
    const longHold = options.longHold === true;
    const attackMs = 200;
    const releaseMs = 300;
    const holdMs = longHold ? 1500 : 400;
    const heightMs = (options.heightPx ?? 0) / 350 * 1e3;
    const scanMs = longHold ? Math.min(2e3, Math.max(300, heightMs)) : 300;
    return {
      attackMs,
      holdMs,
      releaseMs,
      totalMs: attackMs + holdMs + releaseMs,
      scanDelayMs: 40,
      scanMs,
      scanRepeat: longHold ? 1.5 : 3
    };
  }

  // src/dom-agent-overlay.ts
  var DOM_AGENT_ATTRIBUTE = "data-pencil-agent";
  function resolve(selector) {
    if (!selector) {
      return void 0;
    }
    try {
      return document.querySelector(selector) ?? void 0;
    } catch {
      return void 0;
    }
  }
  function viewportRect() {
    return {
      x: 0,
      y: 0,
      width: window.innerWidth,
      height: window.innerHeight
    };
  }
  function measure(element) {
    if (element?.isConnected) {
      const box = element.getBoundingClientRect();
      if (box.width >= 1 && box.height >= 1) {
        return {
          x: box.left,
          y: box.top,
          width: box.width,
          height: box.height
        };
      }
    }
    return viewportRect();
  }
  function host() {
    return document.body || document.documentElement;
  }
  var AgentOverlay = class {
    constructor() {
      this.pageZoom = 1;
      this.chromeVisible = true;
      this.tickCursor = (now) => {
        if (!this.cursor) {
          return;
        }
        if (this.cursor.motion.isRetired(now, false)) {
          this.removeCursor();
          return;
        }
        this.cursor.motion.advance((now - this.cursor.lastFrame) / 1e3, now);
        this.cursor.lastFrame = now;
        const wobble = this.cursor.motion.wobble(now, this.cursor.wobble);
        const x = this.cursor.motion.currentX + this.chrome(wobble.x);
        const y = this.cursor.motion.currentY + this.chrome(wobble.y);
        this.cursor.root.style.transform = \`translate3d(\${x}px, \${y}px, 0)\`;
        this.cursor.root.style.opacity = \`\${this.cursor.motion.opacity(now, false)}\`;
        this.cursor.frame = requestAnimationFrame(this.tickCursor);
      };
      document.querySelectorAll(\`[\${DOM_AGENT_ATTRIBUTE}]\`).forEach((el) => {
        el.remove();
      });
    }
    chrome(screenPx) {
      return screenPx / (this.pageZoom > 0 ? this.pageZoom : 1);
    }
    createRoot(zIndex) {
      const root = document.createElement("div");
      root.setAttribute(DOM_AGENT_ATTRIBUTE, "");
      root.setAttribute("aria-hidden", "true");
      root.style.cssText = \`position:fixed;left:0;top:0;pointer-events:none;box-sizing:border-box;z-index:\${zIndex};\`;
      if (!this.chromeVisible) {
        root.style.display = "none";
      }
      return root;
    }
    removeRing() {
      if (!this.ring) {
        return;
      }
      const current = this.ring;
      this.ring = void 0;
      cancelAnimationFrame(current.frame);
      current.animation.onfinish = null;
      current.animation.oncancel = null;
      current.animation.cancel();
      current.root.remove();
    }
    flash(options) {
      this.removeRing();
      const element = resolve(options.selector);
      const start = measure(element);
      if (start.width < 1 || start.height < 1) {
        return;
      }
      const color = options.color || AGENT_PRESENCE_COLOR;
      const timing = getAgentFlashTiming({
        longHold: options.longHold,
        heightPx: start.height
      });
      const delay2 = options.delayMs && options.delayMs > 0 ? options.delayMs : 0;
      const root = this.createRoot(2147483647);
      root.style.width = \`\${start.width}px\`;
      root.style.height = \`\${start.height}px\`;
      const box = document.createElement("div");
      box.style.cssText = "position:absolute;top:0;right:0;bottom:0;left:0;box-sizing:border-box;overflow:hidden;opacity:0;";
      box.style.border = \`\${this.chrome(2)}px solid \${color}\`;
      const band = document.createElement("div");
      band.style.cssText = "position:absolute;left:0;right:0;top:0;height:100%;transform:translateY(-100%);";
      band.style.background = \`linear-gradient(to bottom, transparent, \${color})\`;
      band.style.opacity = "0.4";
      box.appendChild(band);
      root.appendChild(box);
      host().appendChild(root);
      const animation = box.animate(
        [
          {
            opacity: 0,
            easing: "cubic-bezier(0.34, 1.65, 0.64, 1)"
          },
          {
            opacity: 1,
            offset: timing.attackMs / timing.totalMs
          },
          {
            opacity: 1,
            offset: (timing.attackMs + timing.holdMs) / timing.totalMs,
            easing: "cubic-bezier(0.215, 0.61, 0.355, 1)"
          },
          { opacity: 0 }
        ],
        { duration: timing.totalMs, delay: delay2, fill: "none" }
      );
      band.animate(
        [{ transform: "translateY(-100%)" }, { transform: "translateY(100%)" }],
        {
          duration: timing.scanMs,
          delay: delay2 + timing.scanDelayMs,
          easing: "linear",
          fill: "none"
        }
      );
      const track = () => {
        if (!this.ring || !root.isConnected) {
          return;
        }
        if (element && !element.isConnected) {
          this.removeRing();
          return;
        }
        const rect = measure(element);
        root.style.transform = \`translate3d(\${rect.x}px, \${rect.y}px, 0)\`;
        root.style.width = \`\${rect.width}px\`;
        root.style.height = \`\${rect.height}px\`;
        this.ring.frame = requestAnimationFrame(track);
      };
      this.ring = { root, animation, frame: 0 };
      root.style.transform = \`translate3d(\${start.x}px, \${start.y}px, 0)\`;
      this.ring.frame = requestAnimationFrame(track);
      animation.onfinish = () => this.removeRing();
      animation.oncancel = () => this.removeRing();
    }
    removeCursor() {
      if (!this.cursor) {
        return;
      }
      cancelAnimationFrame(this.cursor.frame);
      this.cursor.root.remove();
      this.cursor = void 0;
    }
    buildCursorView(options, geometry) {
      const color = options.color || AGENT_PRESENCE_COLOR;
      const shadowOffset = this.chrome(geometry.shadowOffset);
      const shadowBlur = this.chrome(geometry.shadowBlur);
      const root = this.createRoot(2147483646);
      root.style.opacity = "0";
      const wrap = document.createElement("div");
      wrap.style.cssText = "position:absolute;";
      wrap.style.left = \`\${-this.chrome(geometry.tipOffsetX)}px\`;
      wrap.style.top = \`\${-this.chrome(geometry.tipOffsetY)}px\`;
      const svgNS = "http://www.w3.org/2000/svg";
      const svg = document.createElementNS(svgNS, "svg");
      svg.setAttribute(
        "viewBox",
        \`0 0 \${AGENT_CURSOR_VIEWBOX} \${AGENT_CURSOR_VIEWBOX}\`
      );
      svg.style.cssText = "position:absolute;left:0;top:0;overflow:visible;";
      svg.style.width = \`\${this.chrome(geometry.size)}px\`;
      svg.style.height = \`\${this.chrome(geometry.size)}px\`;
      svg.style.filter = \`drop-shadow(0 \${shadowOffset}px \${shadowBlur}px \${AGENT_CURSOR_SHADOW_COLOR})\`;
      const path = document.createElementNS(svgNS, "path");
      path.setAttribute("d", AGENT_CURSOR_SVG_PATH);
      path.setAttribute("fill", color);
      path.setAttribute("stroke", AGENT_CURSOR_OUTLINE_COLOR);
      path.setAttribute(
        "stroke-width",
        \`\${2 * geometry.outlineWidth * AGENT_CURSOR_VIEWBOX / geometry.size}\`
      );
      path.setAttribute("stroke-linejoin", "round");
      path.setAttribute("paint-order", "stroke");
      svg.appendChild(path);
      wrap.appendChild(svg);
      if (options.label) {
        const [top, right, bottom, left] = geometry.labelPadding;
        const chip = document.createElement("div");
        chip.style.cssText = "position:absolute;white-space:nowrap;line-height:1;box-sizing:border-box;";
        chip.style.left = \`\${this.chrome(geometry.labelOffset)}px\`;
        chip.style.top = \`\${this.chrome(geometry.labelOffset)}px\`;
        chip.style.padding = \`\${this.chrome(top)}px \${this.chrome(right)}px \${this.chrome(bottom)}px \${this.chrome(left)}px\`;
        chip.style.borderRadius = \`\${this.chrome(geometry.labelCornerRadius)}px\`;
        chip.style.background = color;
        chip.style.color = options.textColor || AGENT_CURSOR_OUTLINE_COLOR;
        chip.style.font = \`\${AGENT_CURSOR_FONT_WEIGHT} \${this.chrome(geometry.fontSize)}px \${AGENT_CURSOR_FONT_FAMILY},-apple-system,BlinkMacSystemFont,system-ui,sans-serif\`;
        chip.style.boxShadow = \`0 \${shadowOffset}px \${shadowBlur}px \${AGENT_CURSOR_LABEL_SHADOW_COLOR}\`;
        chip.textContent = options.label;
        wrap.appendChild(chip);
      }
      root.appendChild(wrap);
      return root;
    }
    moveCursor(options) {
      const geometry = options?.geometry;
      if (!geometry) {
        this.removeCursor();
        return "none";
      }
      const rect = measure(resolve(options.selector));
      if (rect.width < 1 || rect.height < 1) {
        return "none";
      }
      const target = AgentCursorMotion.pickTarget(rect);
      const key = \`\${options.label ?? ""}|\${options.color ?? ""}|\${geometry.size}|\${options.textColor ?? ""}\`;
      const now = performance.now();
      if (this.cursor && this.cursor.key !== key) {
        this.removeCursor();
      }
      if (!this.cursor) {
        this.cursor = {
          root: this.buildCursorView(options, geometry),
          key,
          wobble: options.wobble !== false,
          motion: new AgentCursorMotion(now),
          lastFrame: now,
          frame: 0
        };
        host().appendChild(this.cursor.root);
        this.cursor.motion.activate(target.x, target.y, now);
        this.cursor.frame = requestAnimationFrame(this.tickCursor);
        return "spawned";
      }
      this.cursor.wobble = options.wobble !== false;
      return this.cursor.motion.activate(target.x, target.y, now) ? "spawned" : "kept";
    }
    setPageZoom(factor) {
      this.pageZoom = typeof factor === "number" && factor > 0 ? factor : 1;
    }
    // One round trip, so a capture cannot start between the cursor and the ring.
    applyPresence(payload) {
      this.setPageZoom(payload.zoom);
      const moved = this.moveCursor(payload.cursor ?? void 0);
      this.flash({ ...payload.flash, delayMs: moved === "kept" ? 300 : 0 });
    }
    setChromeVisible(visible) {
      this.chromeVisible = visible;
      if (!visible) {
        this.removeRing();
      }
      if (this.cursor) {
        this.cursor.root.style.display = visible ? "" : "none";
      }
    }
  };

  // ../shared/dist/esm/browser-import/css-url.js
  function splitCSSArguments(input) {
    const parts = [];
    let depth = 0;
    let current = "";
    for (const ch of input) {
      if (ch === "(") {
        depth++;
      } else if (ch === ")") {
        depth--;
      }
      if (ch === "," && depth === 0) {
        parts.push(current.trim());
        current = "";
      } else {
        current += ch;
      }
    }
    if (current.trim()) {
      parts.push(current.trim());
    }
    return parts;
  }
  function isHexDigit(char) {
    return char >= "0" && char <= "9" || char >= "a" && char <= "f" || char >= "A" && char <= "F";
  }
  function isWhitespace(char) {
    return char === " " || char === "	" || char === "\\n" || char === "\\r" || char === "\\f";
  }
  function consumeEscapedCodePoint(value, backslash) {
    let hexEnd = backslash + 1;
    while (hexEnd < value.length && hexEnd < backslash + 7 && isHexDigit(value[hexEnd])) {
      hexEnd++;
    }
    if (hexEnd > backslash + 1) {
      const codePoint = Number.parseInt(value.slice(backslash + 1, hexEnd), 16);
      let end = hexEnd - 1;
      const terminator = value[end + 1];
      if (terminator === "\\r") {
        end += value[end + 2] === "\\n" ? 2 : 1;
      } else if (terminator === "	" || terminator === "\\n" || terminator === "\\f" || terminator === " ") {
        end++;
      }
      return {
        text: codePoint === 0 || codePoint > 1114111 ? "\\uFFFD" : String.fromCodePoint(codePoint),
        end
      };
    }
    const next = value[backslash + 1];
    if (next === void 0) {
      return { text: "\\uFFFD", end: backslash };
    }
    return { text: next, end: backslash + 1 };
  }
  function consumeStringToken(value, start, quote) {
    let text = "";
    let i = start;
    while (i < value.length) {
      const char = value[i];
      if (char === quote) {
        return { text, end: i };
      }
      if (char === "\\n" || char === "\\r" || char === "\\f") {
        return void 0;
      }
      if (char === "\\\\") {
        const next = value[i + 1];
        if (next === void 0) {
          i++;
          continue;
        }
        if (next === "\\n" || next === "\\f") {
          i += 2;
          continue;
        }
        if (next === "\\r") {
          i += value[i + 2] === "\\n" ? 3 : 2;
          continue;
        }
        const escaped = consumeEscapedCodePoint(value, i);
        text += escaped.text;
        i = escaped.end + 1;
        continue;
      }
      text += char;
      i++;
    }
    return void 0;
  }
  function isNonPrintable(code) {
    return code <= 8 || code === 11 || code >= 14 && code <= 31 || code === 127;
  }
  function consumeUrl(value, start) {
    let i = start;
    while (isWhitespace(value[i])) {
      i++;
    }
    const quote = value[i];
    if (quote === '"' || quote === "'") {
      const string = consumeStringToken(value, i + 1, quote);
      if (!string) {
        return void 0;
      }
      i = string.end + 1;
      while (isWhitespace(value[i])) {
        i++;
      }
      if (i < value.length && value[i] !== ")") {
        return void 0;
      }
      return string.text;
    }
    let text = "";
    while (i < value.length) {
      const char = value[i];
      if (char === ")") {
        return text;
      }
      if (isWhitespace(char)) {
        while (isWhitespace(value[i])) {
          i++;
        }
        if (i >= value.length || value[i] === ")") {
          return text;
        }
        return void 0;
      }
      if (char === '"' || char === "'" || char === "(" || isNonPrintable(value.charCodeAt(i))) {
        return void 0;
      }
      if (char === "\\\\") {
        const next = value[i + 1];
        if (next === "\\n" || next === "\\r" || next === "\\f") {
          return void 0;
        }
        const escaped = consumeEscapedCodePoint(value, i);
        text += escaped.text;
        i = escaped.end + 1;
        continue;
      }
      text += char;
      i++;
    }
    return text;
  }
  function getFirstCSSURL(value) {
    for (let i = 0; i < value.length; i++) {
      const char = value[i];
      if (char === '"' || char === "'") {
        const string = consumeStringToken(value, i + 1, char);
        if (!string) {
          return void 0;
        }
        i = string.end;
        continue;
      }
      if (char === "\\\\") {
        i++;
        continue;
      }
      if ((char === "u" || char === "U") && value.slice(i + 1, i + 4).toLowerCase() === "rl(" && !/[a-z0-9_-]/i.test(value[i - 1] ?? "")) {
        return consumeUrl(value, i + 4) || void 0;
      }
    }
    return void 0;
  }

  // ../shared/dist/esm/base64.js
  function bytesFromBase64(base64) {
    if (typeof Uint8Array.prototype.setFromBase64 === "function") {
      const buffer = new Uint8Array(Math.ceil(base64.length / 4 * 3));
      const { written } = buffer.setFromBase64(base64);
      return buffer.slice(0, written);
    }
    const NodeBuffer = globalThis.Buffer;
    if (typeof NodeBuffer !== "undefined") {
      return new Uint8Array(NodeBuffer.from(base64, "base64"));
    }
    const binary = atob(base64);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) {
      bytes[i] = binary.charCodeAt(i);
    }
    return bytes;
  }
  function bytesToBase64(bytes) {
    if (typeof Uint8Array.prototype.toBase64 === "function") {
      return bytes.toBase64();
    }
    const NodeBuffer = globalThis.Buffer;
    if (typeof NodeBuffer !== "undefined") {
      return NodeBuffer.from(bytes).toString("base64");
    }
    const chunks = [];
    for (let i = 0; i < bytes.length; i += 32768) {
      chunks.push(String.fromCharCode(...bytes.subarray(i, i + 32768)));
    }
    return btoa(chunks.join(""));
  }

  // ../shared/dist/esm/browser-import/data-uri.js
  function decodeDataUri(url) {
    if (!url.startsWith("data:")) {
      return void 0;
    }
    const comma = url.indexOf(",");
    if (comma < 0) {
      return void 0;
    }
    const meta = url.slice(0, comma);
    const payload = url.slice(comma + 1);
    const mime = meta.slice("data:".length).split(";")[0];
    if (/;base64/i.test(meta)) {
      try {
        return { bytes: bytesFromBase64(payload), mime };
      } catch {
        return void 0;
      }
    }
    let text;
    try {
      text = decodeURIComponent(payload);
    } catch {
      text = payload;
    }
    return { bytes: new TextEncoder().encode(text), mime };
  }
  function decodeDataUriText(url) {
    const decoded = decodeDataUri(url);
    return decoded ? new TextDecoder().decode(decoded.bytes) : void 0;
  }

  // src/page-pre-scroll.ts
  var SCROLL_TIMEOUT_MS = 12e3;
  var SETTLE_TIMEOUT_MS = 2e3;
  var SCROLL_STEP_DELAY_MS = 200;
  var BOTTOM_SETTLE_DELAY_MS = 500;
  var CONTENT_POLL_MS = 100;
  var MAX_SCROLL_STEPS = 32;
  var SCROLL_OVERRIDES = [
    ["scroll-behavior", "auto"],
    ["scroll-snap-type", "none"],
    ["overflow-anchor", "none"]
  ];
  var delay = (ms) => new Promise((resolve2) => setTimeout(resolve2, ms));
  var delayUntil = (deadline, ms) => delay(Math.max(0, Math.min(ms, deadline - Date.now())));
  async function waitForContent(deadline) {
    while (Date.now() < deadline) {
      if (isSettled()) return;
      await delayUntil(deadline, CONTENT_POLL_MS);
    }
  }
  function isSettled() {
    if (document.fonts.status === "loading") return false;
    const loadingImages = Array.from(document.images).some(
      (image) => !image.complete && (image.currentSrc || image.src)
    );
    if (loadingImages) return false;
    return !document.getAnimations().some((animation) => {
      const endTime = animation.effect?.getComputedTiming().endTime;
      return animation.playState === "running" && Number.isFinite(endTime);
    });
  }
  async function preScrollPage(maxHeight) {
    const root = document.scrollingElement || document.documentElement;
    if (!root || !document.body || window.innerHeight <= 0) return;
    const { scrollX, scrollY } = window;
    const deadline = Date.now() + SCROLL_TIMEOUT_MS;
    const maxScrollY = () => Math.max(
      0,
      Math.min(root.scrollHeight, maxHeight ?? Infinity) - window.innerHeight
    );
    const atBottom = () => window.scrollY >= maxScrollY() - 1;
    if (maxScrollY() <= 0) return;
    const overrides = [document.documentElement, document.body].flatMap(
      (element) => SCROLL_OVERRIDES.map(([property, value]) => {
        const { style } = element;
        const previous = style.getPropertyValue(property);
        const priority = style.getPropertyPriority(property);
        style.setProperty(property, value, "important");
        return { style, property, previous, priority };
      })
    );
    try {
      window.scrollTo({ left: scrollX, top: 0, behavior: "instant" });
      let previousY = -1;
      while (Date.now() < deadline) {
        await delayUntil(deadline, SCROLL_STEP_DELAY_MS);
        if (atBottom()) {
          await delayUntil(deadline, BOTTOM_SETTLE_DELAY_MS);
          await waitForContent(
            Math.min(deadline, Date.now() + SETTLE_TIMEOUT_MS)
          );
          if (atBottom()) break;
        }
        const currentY = window.scrollY;
        if (currentY <= previousY) break;
        previousY = currentY;
        const step = Math.max(
          window.innerHeight * 0.8,
          maxScrollY() / MAX_SCROLL_STEPS
        );
        window.scrollTo({
          left: scrollX,
          top: Math.min(maxScrollY(), currentY + step),
          behavior: "instant"
        });
      }
    } finally {
      try {
        window.scrollTo({ left: scrollX, top: scrollY, behavior: "instant" });
        await delay(SCROLL_STEP_DELAY_MS);
        await waitForContent(Date.now() + SETTLE_TIMEOUT_MS);
      } finally {
        for (const { style, property, previous, priority } of overrides) {
          if (previous) {
            style.setProperty(property, previous, priority);
          } else {
            style.removeProperty(property);
          }
        }
      }
    }
  }

  // src/dom-crawl.ts
  var CRAWL_FETCH_TIMEOUT_MS = 15e3;
  async function crawlDom(config, resolver, picker) {
    const STYLE_KEYS = config.styleKeys;
    const TEXT_STYLE_KEYS = config.textStyleKeys;
    const componentNameFor = (el) => resolver?.resolve(el) ?? null;
    function componentBoundaryName(el) {
      const name = componentNameFor(el);
      if (!name) return null;
      const parent = el.parentElement;
      if (parent && componentNameFor(parent) === name) return null;
      return name;
    }
    const SKIP_TAGS = /* @__PURE__ */ new Set([
      "script",
      "style",
      "link",
      "meta",
      "head",
      "noscript",
      "template",
      "title"
    ]);
    const RASTER_TAGS = /* @__PURE__ */ new Set([
      "canvas",
      "svg",
      "video",
      "iframe",
      "object",
      "embed"
    ]);
    let nodeCount = 0;
    const MAX_NODES = 5e3;
    let truncated = false;
    const atNodeCap = () => {
      if (nodeCount < MAX_NODES) return false;
      truncated = true;
      return true;
    };
    const round2 = (n) => Math.round(n * 100) / 100;
    const SVG_PAINT_PROPS = [
      "fill",
      "fill-opacity",
      "fill-rule",
      "stroke",
      "stroke-opacity",
      "stroke-width",
      "stroke-linecap",
      "stroke-linejoin",
      "stroke-dasharray",
      "stroke-dashoffset",
      "stop-color",
      "stop-opacity",
      "color",
      "opacity"
    ];
    function inlineSvgPaint(src, dst) {
      if (!dst?.setAttribute) return;
      const cs = getComputedStyle(src);
      for (const prop of SVG_PAINT_PROPS) {
        const value = cs.getPropertyValue(prop);
        if (!value) continue;
        if ((prop === "fill" || prop === "stroke") && value.indexOf("url(") !== -1) {
          continue;
        }
        dst.setAttribute(prop, value);
      }
    }
    function absolutizeSvgImageHrefs(clone) {
      for (const image of clone.querySelectorAll("image")) {
        for (const name of ["href", "xlink:href"]) {
          const value = image.getAttribute(name);
          if (!value || value.startsWith("data:")) continue;
          try {
            image.setAttribute(name, new URL(value, document.baseURI).href);
          } catch (_e) {
          }
        }
      }
    }
    function svgUserViewport(svgEl) {
      try {
        const vb = svgEl.viewBox?.baseVal;
        if (vb && vb.width > 0 && vb.height > 0) {
          return { width: vb.width, height: vb.height };
        }
      } catch (_e) {
      }
      try {
        const w = svgEl.width?.baseVal?.value;
        const h = svgEl.height?.baseVal?.value;
        if (w > 0 && h > 0) return { width: w, height: h };
      } catch (_e) {
      }
      return {
        width: svgEl.clientWidth || 0,
        height: svgEl.clientHeight || 0
      };
    }
    function resolveUseLength(attr, parentSize) {
      if (attr == null || attr === "") return parentSize;
      const raw = String(attr).trim();
      if (raw.endsWith("%")) {
        const pct = parseFloat(raw);
        return Number.isFinite(pct) ? parentSize * pct / 100 : parentSize;
      }
      const n = parseFloat(raw);
      return Number.isFinite(n) ? n : parentSize;
    }
    function expandSvgUses(svgEl, clone) {
      const originalUses = svgEl.querySelectorAll("use");
      const clonedUses = clone.querySelectorAll("use");
      const count = Math.min(originalUses.length, clonedUses.length);
      const parentViewport = svgUserViewport(svgEl);
      for (let i = 0; i < count; i++) {
        const originalUse = originalUses[i];
        const clonedUse = clonedUses[i];
        const href = originalUse.getAttribute("href") || originalUse.getAttribute("xlink:href") || "";
        if (!href.startsWith("#")) continue;
        const target = document.getElementById(href.slice(1));
        if (!target || target === originalUse) continue;
        const tag = (target.localName || "").toLowerCase();
        const viewBox = target.getAttribute("viewBox");
        const hasSymbolViewport = (tag === "symbol" || tag === "svg") && !!viewBox;
        if (hasSymbolViewport) {
          const nested = document.createElementNS(
            "http://www.w3.org/2000/svg",
            "svg"
          );
          const width = resolveUseLength(
            originalUse.getAttribute("width"),
            parentViewport.width
          );
          const height = resolveUseLength(
            originalUse.getAttribute("height"),
            parentViewport.height
          );
          if (width > 0) nested.setAttribute("width", String(width));
          if (height > 0) nested.setAttribute("height", String(height));
          nested.setAttribute("viewBox", viewBox);
          const aspect = target.getAttribute("preserveAspectRatio");
          if (aspect) nested.setAttribute("preserveAspectRatio", aspect);
          const x2 = originalUse.getAttribute("x");
          const y2 = originalUse.getAttribute("y");
          if (x2) nested.setAttribute("x", x2);
          if (y2) nested.setAttribute("y", y2);
          const authoredTransform2 = originalUse.getAttribute("transform");
          if (authoredTransform2) {
            nested.setAttribute("transform", authoredTransform2);
          }
          inlineSvgPaint(originalUse, nested);
          for (const child of target.childNodes) {
            nested.appendChild(child.cloneNode(true));
          }
          clonedUse.replaceWith(nested);
          continue;
        }
        if (tag === "g" || tag === "svg" || tag === "symbol" || tag === "a" || tag === "defs") {
          const group = document.createElementNS(
            "http://www.w3.org/2000/svg",
            "g"
          );
          for (const attr of clonedUse.attributes) {
            if (attr.name === "href" || attr.name === "xlink:href") continue;
            group.setAttribute(attr.name, attr.value);
          }
          const x2 = originalUse.getAttribute("x") || "0";
          const y2 = originalUse.getAttribute("y") || "0";
          const authoredTransform2 = originalUse.getAttribute("transform") || "";
          if (x2 !== "0" || y2 !== "0") {
            group.setAttribute(
              "transform",
              "translate(" + x2 + " " + y2 + ")" + (authoredTransform2 ? \` \${authoredTransform2}\` : "")
            );
          }
          inlineSvgPaint(originalUse, group);
          for (const child of target.childNodes) {
            group.appendChild(child.cloneNode(true));
          }
          clonedUse.replaceWith(group);
          continue;
        }
        const leaf = target.cloneNode(true);
        leaf.removeAttribute("id");
        for (const attr of clonedUse.attributes) {
          if (attr.name === "href" || attr.name === "xlink:href") continue;
          leaf.setAttribute(attr.name, attr.value);
        }
        const x = originalUse.getAttribute("x") || "0";
        const y = originalUse.getAttribute("y") || "0";
        const authoredTransform = originalUse.getAttribute("transform") || "";
        if (x !== "0" || y !== "0" || authoredTransform) {
          const existing = leaf.getAttribute("transform") || "";
          const translate = x !== "0" || y !== "0" ? \`translate(\${x} \${y})\` : "";
          leaf.setAttribute(
            "transform",
            [translate, authoredTransform, existing].filter(Boolean).join(" ")
          );
        }
        inlineSvgPaint(originalUse, leaf);
        clonedUse.replaceWith(leaf);
      }
    }
    function serializeInlineSvg(svgEl) {
      const clone = svgEl.cloneNode(true);
      absolutizeSvgImageHrefs(clone);
      inlineSvgPaint(svgEl, clone);
      const originals = svgEl.querySelectorAll("*");
      const clones = clone.querySelectorAll("*");
      const count = Math.min(originals.length, clones.length);
      for (let i = 0; i < count; i++) inlineSvgPaint(originals[i], clones[i]);
      expandSvgUses(svgEl, clone);
      return clone.outerHTML;
    }
    function captureVideoFrame(video) {
      try {
        if (video.readyState < 2 || !video.videoWidth || !video.videoHeight) {
          return "";
        }
        const MAX_FRAME_DIMENSION = 2048;
        const scale = Math.min(
          1,
          MAX_FRAME_DIMENSION / Math.max(video.videoWidth, video.videoHeight)
        );
        const canvas = document.createElement("canvas");
        canvas.width = Math.max(1, Math.round(video.videoWidth * scale));
        canvas.height = Math.max(1, Math.round(video.videoHeight * scale));
        const context = canvas.getContext("2d");
        if (!context) return "";
        context.drawImage(video, 0, 0, canvas.width, canvas.height);
        return canvas.toDataURL("image/jpeg", 0.9);
      } catch (_e) {
        return "";
      }
    }
    function toPageRect(r, position) {
      const addScroll = position !== "fixed";
      return {
        x: round2(r.left + (addScroll ? window.scrollX : 0)),
        y: round2(r.top + (addScroll ? window.scrollY : 0)),
        w: round2(r.width),
        h: round2(r.height)
      };
    }
    function normalizeFixedDescendants(node) {
      const dx = window.scrollX;
      const dy = window.scrollY;
      if (!dx && !dy) return;
      const shiftRect = (rect) => {
        if (!rect) return;
        rect.x = round2(rect.x - dx);
        rect.y = round2(rect.y - dy);
      };
      const shiftSubtree = (child) => {
        if (child.style && child.style.position === "fixed") return;
        shiftRect(child.rect);
        shiftRect(child.textRect);
        shiftRect(child.captureRect);
        for (const descendant of child.children || []) {
          shiftSubtree(descendant);
        }
      };
      shiftRect(node.textRect);
      for (const child of node.children || []) {
        shiftSubtree(child);
      }
    }
    function markForCapture(node, r, position) {
      node.rasterize = true;
      node.captureRect = toPageRect(r, position);
    }
    const COLOR_FILTER_NAMES = /* @__PURE__ */ new Set([
      "invert",
      "grayscale",
      "brightness",
      "contrast",
      "saturate",
      "sepia",
      "hue-rotate",
      "opacity"
    ]);
    function parseFilterFunctions(filter) {
      const out = [];
      let i = 0;
      while (i < filter.length) {
        while (i < filter.length && /\\s/.test(filter[i])) i++;
        if (i >= filter.length) break;
        const nameStart = i;
        while (i < filter.length && /[a-zA-Z0-9_-]/.test(filter[i])) i++;
        const name = filter.slice(nameStart, i);
        if (!name || filter[i] !== "(") {
          while (i < filter.length && !/\\s/.test(filter[i])) i++;
          continue;
        }
        let depth = 0;
        for (; i < filter.length; i++) {
          if (filter[i] === "(") depth++;
          else if (filter[i] === ")" && --depth === 0) {
            out.push({ name, raw: filter.slice(nameStart, i + 1) });
            i++;
            break;
          }
        }
      }
      return out;
    }
    function colorFilterCss(filter) {
      if (!filter || filter === "none") return "";
      const parts = [];
      for (const fn of parseFilterFunctions(filter)) {
        if (COLOR_FILTER_NAMES.has(fn.name)) parts.push(fn.raw);
      }
      return parts.join(" ");
    }
    function stripColorFilters(filter) {
      if (!filter || filter === "none") return "none";
      const parts = [];
      for (const fn of parseFilterFunctions(filter)) {
        if (!COLOR_FILTER_NAMES.has(fn.name)) parts.push(fn.raw);
      }
      return parts.length > 0 ? parts.join(" ") : "none";
    }
    function bakeImageColorFilter(img, filterCss) {
      try {
        const w = img.naturalWidth;
        const h = img.naturalHeight;
        if (!w || !h) return "";
        const canvas = document.createElement("canvas");
        canvas.width = w;
        canvas.height = h;
        const context = canvas.getContext("2d");
        if (!context) return "";
        context.filter = filterCss;
        context.drawImage(img, 0, 0, w, h);
        const dataUrl = canvas.toDataURL("image/png");
        return dataUrl.indexOf("data:image/") === 0 ? dataUrl : "";
      } catch (_e) {
        return "";
      }
    }
    function applyColorFilters(node, el, r, position) {
      const colorCss = colorFilterCss(node.style.filter);
      if (!colorCss) return;
      if (el instanceof HTMLImageElement) {
        const baked = bakeImageColorFilter(el, colorCss);
        if (baked) {
          node.imageSrc = baked;
          node.style.filter = stripColorFilters(node.style.filter);
          delete node.rasterize;
          delete node.captureRect;
          return;
        }
        if (node.imageSrc) {
          return;
        }
      }
      if (el instanceof HTMLImageElement || el instanceof SVGSVGElement || el instanceof HTMLCanvasElement || el instanceof HTMLVideoElement || node.tag === "object" || node.tag === "embed") {
        markForCapture(node, r, position);
        delete node.imageSrc;
        delete node.svgSource;
        node.style.filter = "none";
      }
    }
    function embedThumbnailUrl(src) {
      if (!src) return "";
      try {
        const u = new URL(src, document.baseURI);
        let id = "";
        const embed = u.pathname.match(/\\/embed\\/([\\w-]{11})/);
        if (embed) id = embed[1];
        else if (u.hostname.indexOf("youtu.be") !== -1) {
          const m = u.pathname.match(/^\\/([\\w-]{11})\\/?$/);
          if (m) id = m[1];
        } else {
          const v = u.searchParams.get("v");
          if (v && /^[\\w-]{11}$/.test(v)) id = v;
        }
        if (id) return \`https://img.youtube.com/vi/\${id}/hqdefault.jpg\`;
      } catch (_e) {
      }
      return "";
    }
    function readMaskImage(cs) {
      const style = cs;
      if (typeof style.getPropertyValue === "function") {
        return style.getPropertyValue("mask-image") || style.getPropertyValue("-webkit-mask-image") || style.maskImage || style.webkitMaskImage || "";
      }
      return cs.maskImage || cs.webkitMaskImage || "";
    }
    function maskPaintUrl(cs) {
      const mask = readMaskImage(cs);
      if (!mask || mask === "none") return "";
      let fallback = "";
      for (const layer of splitCSSArguments(mask)) {
        const url = layer.includes("url(") ? getFirstCSSURL(layer) : void 0;
        if (!url) continue;
        if (/data:image\\/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB/i.test(url)) {
          continue;
        }
        if (url.startsWith("data:image/svg+xml") || /\\.svg(\\?|#|$)/i.test(url) || /(?:\\?|&)image=/i.test(url)) {
          return url;
        }
        if (!fallback) fallback = url;
      }
      return fallback;
    }
    function maskVectorSrc(cs) {
      const url = maskPaintUrl(cs);
      if (!url) return "";
      const bg = cs.backgroundColor;
      const solidBg = bg && bg !== "rgba(0, 0, 0, 0)" && bg !== "transparent";
      if (!solidBg) return "";
      const bgImage = cs.backgroundImage || "";
      if (!bgImage || bgImage === "none") return url;
      if (bgImage.includes("gradient(")) return "";
      const bgUrl = getFirstCSSURL(bgImage) ?? "";
      if (bgUrl.startsWith("data:image/svg+xml") || /\\.svg(\\?|#|$)/i.test(bgUrl) || /(?:\\?|&)image=/i.test(bgUrl)) {
        return url;
      }
      return "";
    }
    function maybeMarkMaskPaint(node, el, captured, r) {
      if (r.width <= 0 || r.height <= 0) return;
      const cs = getComputedStyle(el);
      if (!maskPaintUrl(cs)) return;
      const url = maskVectorSrc(cs);
      if (url) {
        node.maskSrc = url;
        if (url.startsWith("data:image/svg+xml")) {
          try {
            const text = decodeDataUriText(url) ?? "";
            if (text.indexOf("<svg") >= 0 || text.indexOf("<SVG") >= 0) {
              node.svgSource = text;
              return;
            }
          } catch (_e) {
          }
        }
      }
      markForCapture(node, r, captured.position);
    }
    function captureStyle(cs) {
      const out = {};
      for (const key of STYLE_KEYS) {
        const value = Reflect.get(cs, key);
        if (value != null && value !== "") out[key] = String(value);
      }
      return out;
    }
    function captureTextStyle(cs) {
      const out = {};
      for (const key of TEXT_STYLE_KEYS) {
        const value = Reflect.get(cs, key);
        if (value != null && value !== "") out[key] = String(value);
      }
      return out;
    }
    const VISUAL_SELECTOR = "img,picture,svg,canvas,video,iframe,object,embed";
    const VISUAL_TAGS = /* @__PURE__ */ new Set([
      "img",
      "picture",
      "svg",
      "canvas",
      "video",
      "iframe",
      "object",
      "embed"
    ]);
    function containsVisual(el) {
      const t = el.tagName ? el.tagName.toLowerCase() : "";
      if (VISUAL_TAGS.has(t)) return true;
      return !!el.querySelector?.(VISUAL_SELECTOR);
    }
    function normalizeTextContent(raw, cs) {
      const text = raw ? raw.replace(/\\u00a0/g, " ") : "";
      const ws = cs.whiteSpace || "normal";
      const preserve = ws === "pre" || ws === "pre-wrap" || ws === "break-spaces";
      return preserve ? text : text.replace(/\\s+/g, " ").trim();
    }
    function measureTextNode(textNode) {
      const range = document.createRange();
      range.selectNodeContents(textNode);
      let left = Infinity, top = Infinity, right = -Infinity, bottom = -Infinity;
      for (const rc of Array.from(range.getClientRects())) {
        if (rc.width <= 0 || rc.height <= 0) continue;
        if (rc.left < left) left = rc.left;
        if (rc.top < top) top = rc.top;
        if (rc.right > right) right = rc.right;
        if (rc.bottom > bottom) bottom = rc.bottom;
      }
      if (!(right > left) || !(bottom > top)) return null;
      return {
        left: left + window.scrollX,
        top: top + window.scrollY,
        right: right + window.scrollX,
        bottom: bottom + window.scrollY
      };
    }
    function buildTextRun(textNode, cs, consumed) {
      const parts = [];
      let left = Infinity, top = Infinity, right = -Infinity, bottom = -Infinity;
      let measured = false;
      for (let n = textNode; n; n = n.nextSibling) {
        if (n.nodeType === 3) {
          if (consumed) consumed.add(n);
          const content2 = normalizeTextContent(n.textContent, cs);
          if (content2) {
            parts.push(content2);
            const box = measureTextNode(n);
            if (box) {
              measured = true;
              if (box.left < left) left = box.left;
              if (box.top < top) top = box.top;
              if (box.right > right) right = box.right;
              if (box.bottom > bottom) bottom = box.bottom;
            }
          }
          continue;
        }
        if (n.nodeType === 1 && n.tagName === "BR") {
          parts.push("\\n");
          continue;
        }
        break;
      }
      while (parts.length && parts[0] === "\\n") parts.shift();
      while (parts.length && parts[parts.length - 1] === "\\n") parts.pop();
      let content = "";
      for (let i = 0; i < parts.length; i++) {
        const part = parts[i];
        if (part === "\\n") {
          content += "\\n";
          continue;
        }
        if (content.length > 0 && !content.endsWith("\\n") && parts[i - 1] !== "\\n") {
          content += " ";
        }
        content += part;
      }
      if (!content || !measured) return null;
      nodeCount++;
      const run = {
        tag: "#text",
        rect: {
          x: round2(left),
          y: round2(top),
          w: round2(right - left),
          h: round2(bottom - top)
        },
        style: captureTextStyle(cs),
        styleScale: capturedStyleScale(textNode.parentElement),
        isTextLeaf: true,
        text: content,
        children: []
      };
      if (textNode.parentElement && isClosedDetailsContent(textNode.parentElement)) {
        run.enabled = false;
      }
      return run;
    }
    function decodePseudoContent(content) {
      const m = content?.match(/^["'](.*)["']$/);
      return m ? m[1] : "";
    }
    function hostContentBox(el) {
      const host2 = el.getBoundingClientRect();
      const hs = getComputedStyle(el);
      const pf = (v) => parseFloat(v) || 0;
      const sx = window.scrollX;
      const sy = window.scrollY;
      return {
        left: host2.left + sx + pf(hs.borderLeftWidth) + pf(hs.paddingLeft),
        right: host2.right + sx - pf(hs.borderRightWidth) - pf(hs.paddingRight),
        top: host2.top + sy + pf(hs.borderTopWidth) + pf(hs.paddingTop),
        bottom: host2.bottom + sy - pf(hs.borderBottomWidth) - pf(hs.paddingBottom),
        textAlign: hs.textAlign
      };
    }
    function pseudoHasBoxVisual(cs) {
      const bg = cs.backgroundColor;
      if (bg && bg !== "rgba(0, 0, 0, 0)" && bg !== "transparent") {
        return true;
      }
      for (const side of ["Top", "Right", "Bottom", "Left"]) {
        const style = Reflect.get(cs, \`border\${side}Style\`);
        const width = parseFloat(Reflect.get(cs, \`border\${side}Width\`));
        if (style && style !== "none" && width > 0) {
          return true;
        }
      }
      return false;
    }
    function placePseudoInFlow(el, which, cs, boxW, boxH, visualW = boxW, visualH = boxH) {
      const content = hostContentBox(el);
      const pf = (v) => parseFloat(v) || 0;
      const marginLeft = pf(cs.marginLeft);
      const marginTop = pf(cs.marginTop);
      const marginRight = pf(cs.marginRight);
      const marginBottom = pf(cs.marginBottom);
      const insetX = (boxW - visualW) / 2;
      const insetY = (boxH - visualH) / 2;
      let x;
      let y;
      if (cs.display === "block") {
        x = content.left + marginLeft + insetX;
        y = which === "::after" ? content.bottom - marginBottom - boxH + insetY : content.top + marginTop + insetY;
      } else {
        y = (content.top + content.bottom) / 2 - visualH / 2;
        const boxX = which === "::after" ? content.right - boxW - marginRight : content.left + marginLeft;
        x = boxX + insetX;
      }
      return {
        x: round2(x),
        y: round2(y),
        w: round2(visualW),
        h: round2(visualH)
      };
    }
    function capturePseudoInFlow(el, which, cs) {
      const hasBg = cs.backgroundImage && cs.backgroundImage !== "none";
      const boxW = parseFloat(cs.width);
      const boxH = parseFloat(cs.height);
      if (hasBg && boxW > 0 && boxH > 0) {
        const icon = pseudoIconSize(cs.backgroundSize, boxW, boxH);
        nodeCount++;
        return {
          tag: which,
          rect: placePseudoInFlow(el, which, cs, boxW, boxH, icon.w, icon.h),
          style: captureStyle(cs),
          inFlow: true,
          children: []
        };
      }
      if (boxW > 0 && boxH > 0 && pseudoHasBoxVisual(cs)) {
        nodeCount++;
        const box = {
          tag: which,
          rect: placePseudoInFlow(el, which, cs, boxW, boxH),
          style: captureStyle(cs),
          inFlow: true,
          children: []
        };
        const maskUrl = maskVectorSrc(cs);
        if (maskUrl) box.maskSrc = maskUrl;
        return box;
      }
      return capturePseudoGlyph(el, which, cs);
    }
    let glyphMeasureContext = null;
    function measureGlyphWidth(text, cs) {
      try {
        if (!glyphMeasureContext) {
          glyphMeasureContext = document.createElement("canvas").getContext("2d");
        }
        if (!glyphMeasureContext) return 0;
        glyphMeasureContext.font = (cs.fontStyle || "normal") + " " + (cs.fontWeight || "400") + " " + cs.fontSize + " " + cs.fontFamily;
        return glyphMeasureContext.measureText(text).width;
      } catch (_e) {
        return 0;
      }
    }
    function capturePseudoGlyph(el, which, cs) {
      const text = decodePseudoContent(cs.content);
      if (!text.trim()) return null;
      const fontSize = parseFloat(cs.fontSize) || 16;
      let w = parseFloat(cs.width);
      let h = parseFloat(cs.height);
      if (!(w > 0)) w = measureGlyphWidth(text, cs) || fontSize;
      if (!(h > 0)) h = fontSize;
      const content = hostContentBox(el);
      const pf = (v) => parseFloat(v) || 0;
      const y = (content.top + content.bottom) / 2 - h / 2;
      let x;
      if (content.textAlign === "center") {
        x = (content.left + content.right) / 2 - w / 2;
      } else if (which === "::after") {
        x = content.right - w - pf(cs.marginRight);
      } else {
        x = content.left + pf(cs.marginLeft);
      }
      nodeCount++;
      return {
        tag: which,
        rect: { x: round2(x), y: round2(y), w: round2(w), h: round2(h) },
        style: captureStyle(cs),
        isTextLeaf: true,
        text,
        inFlow: true,
        children: []
      };
    }
    function pseudoIconSize(backgroundSize, boxW, boxH) {
      const square = Math.min(boxW, boxH);
      if (!backgroundSize || backgroundSize === "auto" || backgroundSize === "contain" || backgroundSize === "cover") {
        return { w: square, h: square };
      }
      const parts = backgroundSize.split(" ");
      let w = parseFloat(parts[0]);
      let h = parts.length > 1 ? parseFloat(parts[1]) : w;
      if (!(w > 0)) w = h;
      if (!(h > 0)) h = w;
      if (!(w > 0) || !(h > 0)) return { w: square, h: square };
      return { w: Math.min(w, boxW), h: Math.min(h, boxH) };
    }
    function pseudoIconSizeExplicit(backgroundSize, boxW, boxH) {
      if (!backgroundSize || backgroundSize === "auto" || backgroundSize === "contain" || backgroundSize === "cover") {
        return null;
      }
      const parts = backgroundSize.trim().split(/\\s+/);
      let w = parseFloat(parts[0]);
      let h = parts.length > 1 ? parseFloat(parts[1]) : w;
      if (parts[0]?.endsWith("%")) return null;
      if (parts[1]?.endsWith("%")) return null;
      if (!(w > 0)) w = h;
      if (!(h > 0)) h = w;
      if (!(w > 0) || !(h > 0)) return null;
      return { w: Math.min(w, boxW), h: Math.min(h, boxH) };
    }
    function capturePseudo(el, which) {
      const cs = getComputedStyle(el, which);
      if (cs.content === "none" || cs.content === "normal" || cs.display === "none" || cs.visibility === "hidden" || cs.opacity === "0") {
        return null;
      }
      if (cs.position !== "absolute" && cs.position !== "fixed") {
        return capturePseudoInFlow(el, which, cs);
      }
      let containingEl = el;
      while (containingEl.parentElement && getComputedStyle(containingEl).position === "static") {
        containingEl = containingEl.parentElement;
      }
      const cb = containingEl.getBoundingClientRect();
      const cbStyle = getComputedStyle(containingEl);
      const addScroll = cs.position !== "fixed";
      const sx = addScroll ? window.scrollX : 0;
      const sy = addScroll ? window.scrollY : 0;
      const cbLeft = cb.left + sx + (parseFloat(cbStyle.borderLeftWidth) || 0);
      const cbTop = cb.top + sy + (parseFloat(cbStyle.borderTopWidth) || 0);
      const cbRight = cb.right + sx - (parseFloat(cbStyle.borderRightWidth) || 0);
      const cbBottom = cb.bottom + sy - (parseFloat(cbStyle.borderBottomWidth) || 0);
      const num = (v) => v == null || v === "auto" ? void 0 : parseFloat(v);
      const left = num(cs.left);
      const top = num(cs.top);
      const right = num(cs.right);
      const bottom = num(cs.bottom);
      let width = num(cs.width);
      let height = num(cs.height);
      const marginLeft = parseFloat(cs.marginLeft) || 0;
      const marginTop = parseFloat(cs.marginTop) || 0;
      const marginRight = parseFloat(cs.marginRight) || 0;
      const marginBottom = parseFloat(cs.marginBottom) || 0;
      if (width == null && left != null && right != null) {
        width = cbRight - cbLeft - left - right - marginLeft - marginRight;
      }
      if (height == null && top != null && bottom != null) {
        height = cbBottom - cbTop - top - bottom - marginTop - marginBottom;
      }
      if (width == null || height == null || !(width > 0) || !(height > 0)) {
        return null;
      }
      let x;
      if (left != null) x = cbLeft + left + marginLeft;
      else if (right != null) x = cbRight - right - width - marginRight;
      else return null;
      let y;
      if (top != null) y = cbTop + top + marginTop;
      else if (bottom != null) y = cbBottom - bottom - height - marginBottom;
      else return null;
      const hasBg = cs.backgroundImage && cs.backgroundImage !== "none";
      const icon = hasBg ? pseudoIconSizeExplicit(cs.backgroundSize, width, height) : null;
      if (icon && (icon.w < width - 0.5 || icon.h < height - 0.5)) {
        x += (width - icon.w) / 2;
        y += (height - icon.h) / 2;
        width = icon.w;
        height = icon.h;
      }
      nodeCount++;
      const node = {
        tag: which,
        rect: { x: round2(x), y: round2(y), w: round2(width), h: round2(height) },
        style: captureStyle(cs),
        children: []
      };
      const maskUrl = maskVectorSrc(cs);
      if (maskUrl) node.maskSrc = maskUrl;
      const contentText = decodePseudoContent(cs.content);
      if (contentText) {
        node.isTextLeaf = true;
        node.text = contentText;
      }
      return node;
    }
    function isInline(el) {
      const d = getComputedStyle(el).display;
      return d.startsWith("inline") || d === "contents";
    }
    function isInFlowIconPseudo(pseudo) {
      if (!pseudo?.inFlow) return false;
      if (pseudo.isTextLeaf) return true;
      if (pseudo.text?.trim()) return true;
      if (pseudo.maskSrc || pseudo.imageSrc) return true;
      const bg = pseudo.style.backgroundImage;
      return !!bg && bg !== "none";
    }
    function childNodesOf(el) {
      const shadow = el.shadowRoot;
      if (shadow) {
        return Array.from(shadow.childNodes);
      }
      if (el instanceof HTMLSlotElement) {
        return Array.from(el.assignedNodes({ flatten: true }));
      }
      return Array.from(el.childNodes);
    }
    function elementBoxSize(el, cs) {
      if (el instanceof HTMLElement) {
        return { w: el.offsetWidth, h: el.offsetHeight };
      }
      return { w: parseFloat(cs.width) || 0, h: parseFloat(cs.height) || 0 };
    }
    const MATRIX_EPS = 1e-4;
    function matrixLinearParts(transform) {
      const m2 = transform.match(/^matrix\\(\\s*([^)]+)\\)/);
      if (m2) {
        const p = m2[1].split(",").map((v) => parseFloat(v.trim()));
        return p.length < 6 ? null : [p[0], p[1], p[2], p[3]];
      }
      const m3 = transform.match(/^matrix3d\\(\\s*([^)]+)\\)/);
      if (m3) {
        const p = m3[1].split(",").map((v) => parseFloat(v.trim()));
        if (p.length < 16) return null;
        const outOfPlane = [
          p[2],
          p[3],
          p[6],
          p[7],
          p[8],
          p[9],
          p[11],
          p[10] - 1,
          p[15] - 1
        ];
        if (outOfPlane.some((v) => Math.abs(v) > MATRIX_EPS)) return null;
        return [p[0], p[1], p[4], p[5]];
      }
      return null;
    }
    function isNoneTransform(value) {
      return !value || value === "none";
    }
    function hasCssTransform(style) {
      return !(isNoneTransform(style.transform) && isNoneTransform(style.translate) && isNoneTransform(style.rotate) && isNoneTransform(style.scale));
    }
    function scaleComponent(token) {
      const percent = token.endsWith("%");
      const value = parseFloat(percent ? token.slice(0, -1) : token);
      if (!Number.isFinite(value)) return null;
      return percent ? value / 100 : value;
    }
    function scalePropertyXY(scale) {
      if (isNoneTransform(scale)) return [1, 1];
      const tokens = scale.trim().split(/\\s+/);
      const sx = scaleComponent(tokens[0]);
      const sy = tokens.length > 1 ? scaleComponent(tokens[1]) : sx;
      const sz = tokens.length > 2 ? scaleComponent(tokens[2]) : 1;
      if (sx === null || sy === null || sz === null) return null;
      if (Math.abs(sz - 1) > MATRIX_EPS) return null;
      return [sx, sy];
    }
    function rotatePropertyDeg(rotate) {
      if (isNoneTransform(rotate)) return 0;
      const tokens = rotate.trim().split(/\\s+/);
      const angle = tokens[tokens.length - 1];
      const deg = /deg$/.test(angle) ? parseFloat(angle) : NaN;
      if (!Number.isFinite(deg)) return null;
      if (tokens.length === 1) return deg;
      if (tokens.length === 2) return tokens[0] === "z" ? deg : null;
      if (tokens.length === 4) {
        const x = parseFloat(tokens[0]);
        const y = parseFloat(tokens[1]);
        const z = parseFloat(tokens[2]);
        if (Math.abs(x) > MATRIX_EPS || Math.abs(y) > MATRIX_EPS) return null;
        return z < 0 ? -deg : deg;
      }
      return null;
    }
    function isTranslationOnly(style) {
      const scale = scalePropertyXY(style.scale);
      if (!scale || Math.abs(scale[0] - 1) > MATRIX_EPS || Math.abs(scale[1] - 1) > MATRIX_EPS) {
        return false;
      }
      const rotate = rotatePropertyDeg(style.rotate);
      if (rotate === null || Math.abs(rotate) > MATRIX_EPS) return false;
      const transform = style.transform;
      if (isNoneTransform(transform)) return true;
      const linear = matrixLinearParts(transform);
      if (!linear) return false;
      return Math.abs(linear[0] - 1) < MATRIX_EPS && Math.abs(linear[1]) < MATRIX_EPS && Math.abs(linear[2]) < MATRIX_EPS && Math.abs(linear[3] - 1) < MATRIX_EPS;
    }
    function ownUniformScale(style) {
      const scale = scalePropertyXY(style.scale);
      const own = scale && scale[0] > 0 && Math.abs(scale[0] - scale[1]) < MATRIX_EPS ? scale[0] : 1;
      return own * matrixUniformScale(style.transform);
    }
    function matrixUniformScale(transform) {
      if (isNoneTransform(transform)) return 1;
      const linear = matrixLinearParts(transform);
      if (!linear) return 1;
      const [a, b, c, d] = linear;
      if (Math.abs(b) > MATRIX_EPS || Math.abs(c) > MATRIX_EPS) return 1;
      if (!(a > 0) || Math.abs(a - d) > MATRIX_EPS) return 1;
      return a;
    }
    const elementScaleCache = /* @__PURE__ */ new Map();
    function elementScale(el) {
      const cached = elementScaleCache.get(el);
      if (cached !== void 0) return cached;
      const parent = el.parentElement;
      const inherited = parent ? elementScale(parent) : 1;
      const scale = inherited * ownUniformScale(getComputedStyle(el));
      const resolved = Number.isFinite(scale) && scale > 0 ? scale : 1;
      elementScaleCache.set(el, resolved);
      return resolved;
    }
    function capturedStyleScale(el) {
      if (!el) return void 0;
      const scale = elementScale(el);
      return Math.abs(scale - 1) > 1e-3 ? scale : void 0;
    }
    function isScreenReaderOnly(cs) {
      const clip = cs.clip;
      if (clip && clip !== "auto" && clip !== "none") {
        const m = clip.match(/rect\\(([^)]+)\\)/);
        if (m) {
          const parts = m[1].split(",").map((v) => parseFloat(v.trim()));
          if (parts.length >= 4 && parts[2] <= 1 && parts[3] <= 1) return true;
        }
      }
      return false;
    }
    function withUnstuckSticky(el, cs, fn) {
      const styleSnapshot = captureStyle(cs);
      if (cs.position !== "sticky") {
        return fn(styleSnapshot);
      }
      const styledEl = el;
      const prev = styledEl.style.getPropertyValue("position");
      const prio = styledEl.style.getPropertyPriority("position");
      styledEl.style.setProperty("position", "static", "important");
      try {
        return fn(styleSnapshot);
      } finally {
        if (prev) {
          styledEl.style.setProperty("position", prev, prio);
        } else {
          styledEl.style.removeProperty("position");
        }
      }
    }
    function isClosedDetailsContent(el) {
      let node = el;
      while (node && node.nodeType === 1) {
        if (node instanceof HTMLDetailsElement && !node.open) {
          if (el === node) return false;
          const summary = node.querySelector(":scope > summary");
          if (summary && (el === summary || summary.contains(el))) {
            return false;
          }
          return true;
        }
        node = node.parentElement;
      }
      return false;
    }
    function walk(el, underTransform, underDistortion) {
      if (atNodeCap()) return null;
      if (el.hasAttribute("data-pencil-picker")) return null;
      const tag = el.tagName ? el.tagName.toLowerCase() : "";
      if (SKIP_TAGS.has(tag)) return null;
      const cs = getComputedStyle(el);
      if (cs.display === "none" || cs.visibility === "hidden" || cs.opacity === "0") {
        return null;
      }
      if (isScreenReaderOnly(cs)) return null;
      const promoteVisibleDescendants = (host2, hostStyle, nestedTransform, nestedDistortion) => {
        const hasTransform = hasCssTransform(hostStyle);
        const childUnderTransform = nestedTransform || hasTransform;
        const childUnderDistortion = nestedDistortion || hasTransform && !isTranslationOnly(hostStyle);
        const promoted = [];
        const consumed = /* @__PURE__ */ new Set();
        for (const child of childNodesOf(host2)) {
          if (child.nodeType === 3 && (child.textContent || "").trim() && !consumed.has(child)) {
            const run = buildTextRun(child, hostStyle, consumed);
            if (run) promoted.push(run);
          } else if (child.nodeType === 1 && child.tagName !== "BR") {
            const built = walk(
              child,
              childUnderTransform,
              childUnderDistortion
            );
            if (built) promoted.push(built);
          }
        }
        if (promoted.length === 0) return null;
        if (promoted.length === 1) return promoted[0];
        nodeCount++;
        let l = Infinity, t = Infinity, rr = -Infinity, b = -Infinity;
        for (const c of promoted) {
          const cr = c.rect;
          if (cr.x < l) l = cr.x;
          if (cr.y < t) t = cr.y;
          if (cr.x + cr.w > rr) rr = cr.x + cr.w;
          if (cr.y + cr.h > b) b = cr.y + cr.h;
        }
        return {
          tag: "div",
          rect: {
            x: round2(l),
            y: round2(t),
            w: round2(rr - l),
            h: round2(b - t)
          },
          style: {},
          children: promoted
        };
      };
      return withUnstuckSticky(el, cs, (style) => {
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0 || r.width <= 1 && r.height <= 1) {
          if (style.display !== "contents" && (style.overflowX !== "visible" || style.overflowY !== "visible")) {
            return null;
          }
          return promoteVisibleDescendants(
            el,
            style,
            underTransform,
            underDistortion
          );
        }
        const pageRect = toPageRect(r, style.position);
        if (pageRect.x + pageRect.w <= 0 || pageRect.y + pageRect.h <= 0) {
          const hasTransform = hasCssTransform(style);
          const canOverflow = style.overflowX === "visible" || style.overflowY === "visible";
          if (!hasTransform || !canOverflow) {
            return null;
          }
          return promoteVisibleDescendants(
            el,
            style,
            underTransform,
            underDistortion
          );
        }
        nodeCount++;
        const node = {
          tag,
          rect: pageRect,
          style,
          children: []
        };
        const componentName = componentBoundaryName(el);
        if (componentName) {
          node.componentName = componentName;
        }
        if (isClosedDetailsContent(el)) {
          node.enabled = false;
        }
        const finished = finishWalk(
          el,
          node,
          style,
          r,
          underTransform,
          underDistortion
        );
        if (style.position === "fixed") {
          normalizeFixedDescendants(finished);
        }
        return finished;
      });
    }
    function finishWalk(el, node, cs, r, underTransform, underDistortion) {
      const tag = node.tag;
      const scrollEl = el;
      if (scrollEl.scrollTop > 0 || scrollEl.scrollLeft > 0) {
        node.scroll = {
          x: round2(scrollEl.scrollLeft),
          y: round2(scrollEl.scrollTop)
        };
      }
      const hasTransform = hasCssTransform(cs);
      const verticalWriting = cs.writingMode === "vertical-rl" || cs.writingMode === "vertical-lr" || cs.writingMode === "sideways-rl" || cs.writingMode === "sideways-lr" || cs.writingMode === "tb-rl" || cs.writingMode === "tb";
      if (hasTransform || underTransform || verticalWriting) {
        const box = elementBoxSize(el, cs);
        if (box.w > 0 && box.h > 0) {
          node.box = { w: round2(box.w), h: round2(box.h) };
        }
      }
      node.styleScale = capturedStyleScale(el);
      const childUnderTransform = underTransform || hasTransform;
      const childUnderDistortion = underDistortion || hasTransform && !isTranslationOnly(cs);
      const dataset = el.dataset;
      if (dataset && Object.keys(dataset).length > 0) {
        node.dataset = Object.assign({}, dataset);
      }
      if (el.id) node.htmlId = el.id;
      if (tag === "a") {
        const href = el.getAttribute("href");
        if (href) node.href = href;
      }
      if (tag === "video") {
        const video = el;
        const poster = video.poster || "";
        const frameSrc = poster ? "" : captureVideoFrame(video);
        if (poster || frameSrc) {
          node.imageSrc = poster || frameSrc;
        } else {
          markForCapture(node, r, cs.position);
        }
        applyColorFilters(node, el, r, cs.position);
        return node;
      }
      const img = el;
      const imgSrc = tag === "img" ? img.currentSrc || el.getAttribute("src") || "" : "";
      if (RASTER_TAGS.has(tag) || tag === "img" && !imgSrc) {
        node.rasterize = true;
        if (tag === "svg") {
          try {
            const markup = serializeInlineSvg(el);
            if (/<(path|rect|circle|ellipse|line|polyline|polygon|text|image|use)\\b/i.test(
              markup
            )) {
              node.svgSource = markup;
            }
          } catch (_e) {
            try {
              const markup = el.outerHTML;
              if (/<(path|rect|circle|ellipse|line|polyline|polygon|text|image|use)\\b/i.test(
                markup
              )) {
                node.svgSource = markup;
              }
            } catch (_e2) {
            }
          }
        } else if (tag === "canvas") {
          try {
            const canvas = el;
            const dataUrl = canvas.width > 0 && canvas.height > 0 ? canvas.toDataURL("image/png") : "";
            if (dataUrl.indexOf("data:image/") === 0) {
              node.imageSrc = dataUrl;
            } else {
              markForCapture(node, r, cs.position);
            }
          } catch (_e) {
            markForCapture(node, r, cs.position);
          }
        } else if (tag === "iframe") {
          node.rasterize = true;
          const src = el.getAttribute("src") || "";
          if (src) node.embedSrc = src;
          const thumb = embedThumbnailUrl(src);
          if (thumb) node.imageSrc = thumb;
        } else if (tag !== "img") {
          markForCapture(node, r, cs.position);
        }
        applyColorFilters(node, el, r, cs.position);
        return node;
      }
      if (tag === "img") {
        node.imageSrc = imgSrc;
        applyColorFilters(node, el, r, cs.position);
        return node;
      }
      if (tag === "input" || tag === "textarea") {
        const control = el;
        const type = (el.getAttribute("type") || "text").toLowerCase();
        if (tag === "input") {
          node.inputType = type;
        }
        const NON_TEXT_INPUTS = /* @__PURE__ */ new Set([
          "checkbox",
          "radio",
          "hidden",
          "range",
          "color",
          "file",
          "image"
        ]);
        let controlText = "";
        if (tag === "textarea") {
          controlText = control.value || control.placeholder || "";
        } else if (!NON_TEXT_INPUTS.has(type)) {
          controlText = control.value || control.placeholder || "";
        }
        if (controlText.trim().length > 0) {
          node.isTextLeaf = true;
          node.text = controlText;
        }
        if (tag === "input" && !control.value && control.placeholder && controlText === control.placeholder) {
          try {
            const phColor = getComputedStyle(el, "::placeholder").color;
            if (phColor) node.style.color = phColor;
          } catch (_e) {
          }
        }
        maybeMarkMaskPaint(node, el, cs, r);
        return node;
      }
      const pseudoBefore = capturePseudo(el, "::before");
      const pseudoAfter = capturePseudo(el, "::after");
      if (pseudoBefore) node.children.push(pseudoBefore);
      const hasInFlowIconPseudo = isInFlowIconPseudo(pseudoBefore) || isInFlowIconPseudo(pseudoAfter);
      if (pseudoBefore) delete pseudoBefore.inFlow;
      if (pseudoAfter) delete pseudoAfter.inFlow;
      const childNodes = childNodesOf(el);
      const elementChildren = childNodes.filter(
        (n) => n.nodeType === 1 && n.tagName !== "BR"
      );
      const directText = childNodes.some(
        (n) => n.nodeType === 3 && (n.textContent || "").trim()
      );
      const innerText = el.innerText;
      let text = innerText ? innerText.replace(/\\u00a0/g, " ") : "";
      if (!text.trim() && el.shadowRoot) {
        text = childNodes.map(
          (n) => n.nodeType === 3 ? n.textContent : n.nodeType === 1 && n.innerText ? n.innerText : ""
        ).join("").replace(/\\u00a0/g, " ");
      }
      const isTextLeaf = !hasInFlowIconPseudo && text.trim().length > 0 && (elementChildren.length === 0 || directText && elementChildren.every((c) => isInline(c) && !containsVisual(c)));
      if (isTextLeaf) {
        node.isTextLeaf = true;
        node.text = text;
        if (!childUnderDistortion) {
          try {
            const range = document.createRange();
            range.selectNodeContents(el);
            let l = Infinity, t2 = Infinity, rr = -Infinity, b = -Infinity;
            for (const rc of Array.from(range.getClientRects())) {
              if (rc.width <= 0 || rc.height <= 0) continue;
              if (rc.left < l) l = rc.left;
              if (rc.top < t2) t2 = rc.top;
              if (rc.right > rr) rr = rc.right;
              if (rc.bottom > b) b = rc.bottom;
            }
            if (rr > l && b > t2) {
              node.textRect = {
                x: round2(l + window.scrollX),
                y: round2(t2 + window.scrollY),
                w: round2(rr - l),
                h: round2(b - t2)
              };
            }
          } catch (_e) {
          }
        }
        if (pseudoAfter) node.children.push(pseudoAfter);
        maybeMarkMaskPaint(node, el, cs, r);
        return node;
      }
      const consumed = /* @__PURE__ */ new Set();
      for (const child of childNodes) {
        if (child.nodeType === 3 && (child.textContent || "").trim() && !consumed.has(child)) {
          const run = buildTextRun(child, cs, consumed);
          if (run) node.children.push(run);
        } else if (child.nodeType === 1 && child.tagName !== "BR") {
          const built = walk(
            child,
            childUnderTransform,
            childUnderDistortion
          );
          if (built) node.children.push(built);
        }
      }
      if (pseudoAfter) node.children.push(pseudoAfter);
      maybeMarkMaskPaint(node, el, cs, r);
      return node;
    }
    function isTransparentBg(value) {
      return !value || value === "transparent" || value === "rgba(0, 0, 0, 0)" || value === "rgba(0,0,0,0)";
    }
    function pageCanvasColor() {
      const bodyBg = getComputedStyle(document.body).backgroundColor;
      if (!isTransparentBg(bodyBg)) return bodyBg;
      const htmlBg = getComputedStyle(document.documentElement).backgroundColor;
      if (!isTransparentBg(htmlBg)) return htmlBg;
      const probe = document.createElement("div");
      probe.style.cssText = "position:absolute;left:0;top:0;width:1px;height:1px;pointer-events:none;background-color:Canvas";
      document.documentElement.appendChild(probe);
      const canvas = getComputedStyle(probe).backgroundColor;
      probe.remove();
      return isTransparentBg(canvas) ? "rgb(255, 255, 255)" : canvas;
    }
    const picked = picker?.selected;
    const wholePage = !picked?.isConnected || picked === document.body;
    if (wholePage) await preScrollPage().catch(() => {
    });
    if (picker) picker.hideOverlay();
    const rootElement = picked?.isConnected && picked !== document.body ? picked : document.body;
    const root = walk(rootElement, false, false) || {
      tag: "body",
      rect: { x: 0, y: 0, w: window.innerWidth, h: window.innerHeight },
      style: {},
      children: []
    };
    if (picker) picker.showOverlay();
    const pageBackground = wholePage ? pageCanvasColor() : void 0;
    const documentHeight = wholePage ? Math.max(
      document.documentElement.scrollHeight,
      document.documentElement.offsetHeight,
      document.documentElement.clientHeight,
      document.body.scrollHeight,
      document.body.offsetHeight,
      document.body.clientHeight
    ) : 0;
    const fontFaces = [];
    const seenFontFaces = /* @__PURE__ */ new Set();
    const resolveSrcUrls = (src, base) => src.replace(
      /url\\(\\s*(['"]?)([^'")]+)\\1\\s*\\)/g,
      (whole, _q, url) => {
        if (/^(data|https?):/i.test(url)) return whole;
        try {
          return \`url("\${new URL(url, base).href}")\`;
        } catch (_e) {
          return whole;
        }
      }
    );
    const collectFontFaces = (rules, styleSheetUrl) => {
      for (const rule of Array.from(rules)) {
        if (rule.cssRules) {
          try {
            collectFontFaces(rule.cssRules, styleSheetUrl);
          } catch (_e) {
          }
        }
        if (rule.styleSheet) {
          try {
            collectFontFaces(
              rule.styleSheet.cssRules,
              rule.styleSheet.href || styleSheetUrl
            );
          } catch (_e) {
          }
        }
        if (rule.type !== 5 || !rule.style) continue;
        const family = (rule.style.getPropertyValue("font-family") || "").trim().replace(/^['"]|['"]$/g, "");
        const src = (rule.style.getPropertyValue("src") || "").trim();
        if (!family || !src) continue;
        const weight = (rule.style.getPropertyValue("font-weight") || "").trim() || void 0;
        const style = (rule.style.getPropertyValue("font-style") || "").trim() || void 0;
        const key = \`\${family}|\${weight || ""}|\${style || ""}\`;
        if (seenFontFaces.has(key)) continue;
        seenFontFaces.add(key);
        const base = rule.parentStyleSheet?.href || styleSheetUrl || location.href;
        fontFaces.push({ family, src: resolveSrcUrls(src, base), weight, style });
      }
    };
    const blockedStyleSheetUrls = [];
    try {
      for (const sheet of Array.from(document.styleSheets)) {
        let rules;
        try {
          rules = sheet.cssRules;
        } catch (_e) {
          if (sheet.href) blockedStyleSheetUrls.push(sheet.href);
          continue;
        }
        if (rules) collectFontFaces(rules, sheet.href || location.href);
      }
    } catch (_e) {
    }
    const MAX_EXTERNAL_STYLE_SHEETS = 128;
    const MAX_EXTERNAL_STYLE_SHEET_BYTES = 2 * 1024 * 1024;
    const MAX_TOTAL_EXTERNAL_STYLE_BYTES = 16 * 1024 * 1024;
    let externalStyleSheetBytes = 0;
    const readBoundedStyleSheet = async (response) => {
      const declaredLength = Number(response.headers.get("content-length"));
      if (Number.isFinite(declaredLength) && declaredLength > MAX_EXTERNAL_STYLE_SHEET_BYTES) {
        return null;
      }
      if (!response.body) return null;
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let bytes = 0;
      let text = "";
      while (true) {
        const chunk = await reader.read();
        if (chunk.done) break;
        bytes += chunk.value.byteLength;
        externalStyleSheetBytes += chunk.value.byteLength;
        if (bytes > MAX_EXTERNAL_STYLE_SHEET_BYTES || externalStyleSheetBytes > MAX_TOTAL_EXTERNAL_STYLE_BYTES) {
          await reader.cancel();
          return null;
        }
        text += decoder.decode(chunk.value, { stream: true });
      }
      return text + decoder.decode();
    };
    const externalStyleSheetTasks = [];
    for (const url of blockedStyleSheetUrls.slice(0, MAX_EXTERNAL_STYLE_SHEETS)) {
      externalStyleSheetTasks.push(
        (async () => {
          try {
            const response = await fetch(url, {
              signal: AbortSignal.timeout(CRAWL_FETCH_TIMEOUT_MS)
            });
            if (!response.ok) return null;
            const text = await readBoundedStyleSheet(response);
            if (!text || !/@font-face/i.test(text)) return null;
            return { url, text };
          } catch (_e) {
            return null;
          }
        })()
      );
    }
    const externalStyleSheets = await Promise.all(externalStyleSheetTasks);
    for (const external of externalStyleSheets) {
      if (!external) continue;
      try {
        const sheet = new CSSStyleSheet();
        sheet.replaceSync(external.text);
        collectFontFaces(sheet.cssRules, external.url);
      } catch (_e) {
      }
    }
    const maskNodes = [];
    const collectMaskNodes = (node) => {
      if (node.maskSrc && !node.svgSource) maskNodes.push(node);
      for (const child of node.children) collectMaskNodes(child);
    };
    collectMaskNodes(root);
    const uniqueMaskUrls = /* @__PURE__ */ new Map();
    for (const node of maskNodes) {
      const url = node.maskSrc;
      const list = uniqueMaskUrls.get(url);
      if (list) list.push(node);
      else uniqueMaskUrls.set(url, [node]);
    }
    await Promise.all(
      [...uniqueMaskUrls].map(async ([url, nodes]) => {
        try {
          let text = "";
          if (url.startsWith("data:image/svg+xml")) {
            text = decodeDataUriText(url) ?? "";
            if (!text) return;
          } else {
            const response = await fetch(url, {
              credentials: "same-origin",
              signal: AbortSignal.timeout(CRAWL_FETCH_TIMEOUT_MS)
            });
            if (!response.ok) return;
            text = await response.text();
          }
          const trimmed = text.trim();
          if (trimmed.indexOf("<svg") < 0 && trimmed.indexOf("<SVG") < 0 && trimmed.indexOf("<?xml") !== 0) {
            return;
          }
          for (const node of nodes) {
            node.svgSource = text;
            delete node.rasterize;
            delete node.captureRect;
          }
        } catch (_e) {
        }
      })
    );
    return {
      url: location.href,
      viewport: { w: window.innerWidth, h: window.innerHeight },
      documentHeight: documentHeight > window.innerHeight ? round2(documentHeight) : void 0,
      dpr: window.devicePixelRatio || 1,
      root,
      pageBackground,
      fontFaces,
      truncated: truncated || void 0
    };
  }

  // ../shared/dist/esm/browser-import/colors.js
  var COLORS = {
    LIGHT_BLUE: "#3D99FF",
    PURPLE: "#9580FF"
  };
  function hexToRgba(hex, alpha) {
    const r = Number.parseInt(hex.slice(1, 3), 16);
    const g = Number.parseInt(hex.slice(3, 5), 16);
    const b = Number.parseInt(hex.slice(5, 7), 16);
    return \`rgba(\${r},\${g},\${b},\${alpha})\`;
  }

  // src/dom-picker.ts
  var DOM_PICKER_CONFIG = {
    color: COLORS.LIGHT_BLUE,
    fill: hexToRgba(COLORS.LIGHT_BLUE, 0.1)
  };
  function describe(element) {
    let label = element.tagName.toLowerCase();
    if (element.id) label += \`#\${element.id}\`;
    const classAttr = element.getAttribute?.("class");
    if (classAttr) {
      const classes = classAttr.trim().split(/\\s+/);
      for (let i = 0; i < classes.length && i < 2; i++) {
        if (classes[i]) label += \`.\${classes[i]}\`;
      }
    }
    return label.length > 48 ? \`\${label.slice(0, 48)}\\u2026\` : label;
  }
  function placeBox(box, rect) {
    box.style.display = "block";
    box.style.left = \`\${rect.left}px\`;
    box.style.top = \`\${rect.top}px\`;
    box.style.width = \`\${rect.width}px\`;
    box.style.height = \`\${rect.height}px\`;
  }
  function hideChips(descChip, sizeChipEl) {
    descChip.style.display = "none";
    sizeChipEl.style.display = "none";
  }
  function buildChain(element) {
    const chain = [];
    let el = element;
    while (el && el !== document.documentElement) {
      chain.unshift(el);
      el = el.parentElement;
    }
    return chain;
  }
  function ensurePickSelector(element) {
    let id = element.getAttribute("data-pencil-pick-id");
    if (!id) {
      id = \`p\${Math.random().toString(36).slice(2, 8)}\`;
      element.setAttribute("data-pencil-pick-id", id);
    }
    return \`[data-pencil-pick-id="\${id}"]\`;
  }
  function isZeroLength(value) {
    return value === "0px" || value === "0" || value === "0%";
  }
  function collapseBox(top, right, bottom, left) {
    if (isZeroLength(top) && isZeroLength(right) && isZeroLength(bottom) && isZeroLength(left)) {
      return void 0;
    }
    if (top === right && right === bottom && bottom === left) return top;
    if (top === bottom && right === left) return \`\${top} \${right}\`;
    if (right === left) return \`\${top} \${right} \${bottom}\`;
    return \`\${top} \${right} \${bottom} \${left}\`;
  }
  function firstFontFamily(value) {
    const first = (value.split(",")[0] ?? value).trim();
    return first.replace(/^["']|["']$/g, "");
  }
  var TYPOGRAPHIC_TAGS = /* @__PURE__ */ new Set([
    "a",
    "abbr",
    "b",
    "blockquote",
    "button",
    "caption",
    "cite",
    "code",
    "dd",
    "dfn",
    "dt",
    "em",
    "figcaption",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "i",
    "input",
    "label",
    "legend",
    "li",
    "mark",
    "option",
    "p",
    "pre",
    "q",
    "s",
    "small",
    "span",
    "strong",
    "sub",
    "summary",
    "sup",
    "td",
    "textarea",
    "th",
    "time",
    "u",
    "var"
  ]);
  function isTypographicElement(element) {
    const tag = element.tagName.toLowerCase();
    if (element.namespaceURI === "http://www.w3.org/2000/svg") {
      return tag === "text" || tag === "tspan" || tag === "textpath";
    }
    if (TYPOGRAPHIC_TAGS.has(tag)) return true;
    for (let i = 0; i < element.childNodes.length; i++) {
      const node = element.childNodes[i];
      if (node.nodeType === Node.TEXT_NODE && (node.textContent?.trim().length ?? 0) > 0) {
        return true;
      }
    }
    return false;
  }
  function isFlexItem(element, cs) {
    if (cs.position === "absolute" || cs.position === "fixed") return false;
    const parent = element.parentElement;
    if (!parent) return false;
    const parentDisplay = getComputedStyle(parent).display;
    return parentDisplay === "flex" || parentDisplay === "inline-flex";
  }
  function flexItemSizing(element, cs) {
    if (!isFlexItem(element, cs)) return void 0;
    const flex = (cs.flex || "").trim();
    const parts = flex && flex !== "none" ? flex.split(/\\s+/) : null;
    return {
      grow: parts?.[0] || cs.flexGrow,
      shrink: parts?.[1] || cs.flexShrink,
      basis: parts?.[2] || cs.flexBasis
    };
  }
  function summarizeStyles(element) {
    const cs = getComputedStyle(element);
    const styles = {};
    if (cs.backgroundColor) styles.backgroundColor = cs.backgroundColor;
    const bgImage = cs.backgroundImage;
    if (bgImage && bgImage !== "none" && /gradient\\(/i.test(bgImage)) {
      styles.backgroundImage = bgImage;
    }
    const borderWidths = [
      cs.borderTopWidth,
      cs.borderRightWidth,
      cs.borderBottomWidth,
      cs.borderLeftWidth
    ];
    const borderStyles = [
      cs.borderTopStyle,
      cs.borderRightStyle,
      cs.borderBottomStyle,
      cs.borderLeftStyle
    ];
    const borderColors = [
      cs.borderTopColor,
      cs.borderRightColor,
      cs.borderBottomColor,
      cs.borderLeftColor
    ];
    const borderIndex = borderWidths.findIndex(
      (width, i) => !isZeroLength(width) && borderStyles[i] !== "none"
    );
    if (borderIndex !== -1) {
      const uniform = borderWidths.every((w) => w === borderWidths[0]) && borderStyles.every((s) => s === borderStyles[0]) && borderColors.every((c) => c === borderColors[0]);
      const i = uniform ? 0 : borderIndex;
      styles.border = \`\${borderWidths[i]} \${borderStyles[i]}\`;
      if (borderColors[i]) styles.borderColor = borderColors[i];
    }
    const radius = collapseBox(
      cs.borderTopLeftRadius,
      cs.borderTopRightRadius,
      cs.borderBottomRightRadius,
      cs.borderBottomLeftRadius
    );
    if (radius) styles.borderRadius = radius;
    const padding = collapseBox(
      cs.paddingTop,
      cs.paddingRight,
      cs.paddingBottom,
      cs.paddingLeft
    );
    if (padding) styles.padding = padding;
    const margin = collapseBox(
      cs.marginTop,
      cs.marginRight,
      cs.marginBottom,
      cs.marginLeft
    );
    if (margin) styles.margin = margin;
    if (isTypographicElement(element)) {
      if (cs.color) styles.color = cs.color;
      if (cs.fontFamily) styles.fontFamily = firstFontFamily(cs.fontFamily);
      if (cs.fontSize) styles.fontSize = cs.fontSize;
      if (cs.fontWeight && cs.fontWeight !== "400" && cs.fontWeight !== "normal") {
        styles.fontWeight = cs.fontWeight;
      }
      if (cs.lineHeight && cs.lineHeight !== "normal") {
        styles.lineHeight = cs.lineHeight;
      }
    }
    const display = cs.display;
    if (display === "flex" || display === "inline-flex" || display === "grid" || display === "inline-grid" || display === "none") {
      styles.display = display;
      if ((display === "flex" || display === "inline-flex") && cs.flexDirection && cs.flexDirection !== "row") {
        styles.flexDirection = cs.flexDirection;
      }
      if (cs.justifyContent && cs.justifyContent !== "normal" && cs.justifyContent !== "flex-start" && cs.justifyContent !== "start") {
        styles.justifyContent = cs.justifyContent;
      }
      if (cs.alignItems && cs.alignItems !== "normal" && cs.alignItems !== "stretch") {
        styles.alignItems = cs.alignItems;
      }
      if (cs.gap && !isZeroLength(cs.gap)) styles.gap = cs.gap;
    }
    const flex = flexItemSizing(element, cs);
    if (flex) styles.flex = flex;
    if (cs.position && cs.position !== "static") {
      styles.position = cs.position;
      if (cs.top !== "auto") styles.top = cs.top;
      if (cs.right !== "auto") styles.right = cs.right;
      if (cs.bottom !== "auto") styles.bottom = cs.bottom;
      if (cs.left !== "auto") styles.left = cs.left;
    }
    if (cs.zIndex && cs.zIndex !== "auto") styles.zIndex = cs.zIndex;
    if (cs.opacity && cs.opacity !== "1") styles.opacity = cs.opacity;
    if (cs.boxShadow && cs.boxShadow !== "none") {
      styles.boxShadow = cs.boxShadow;
    }
    return Object.keys(styles).length > 0 ? styles : void 0;
  }
  function selectableChild(parent) {
    for (const child of parent.children) {
      if (child.hasAttribute("data-pencil-picker")) continue;
      const rect = child.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0) return child;
    }
    return null;
  }
  function selectableSibling(element, direction) {
    let el = direction > 0 ? element.nextElementSibling : element.previousElementSibling;
    while (el) {
      if (!el.hasAttribute("data-pencil-picker")) {
        const rect = el.getBoundingClientRect();
        if (rect.width > 0 && rect.height > 0) return el;
      }
      el = direction > 0 ? el.nextElementSibling : el.previousElementSibling;
    }
    return null;
  }
  function pickTarget(event) {
    const element = event.target;
    return element instanceof Element && !element.hasAttribute("data-pencil-picker") ? element : null;
  }
  function swallow(event) {
    event.preventDefault();
    event.stopImmediatePropagation();
  }
  var DomPicker = class {
    constructor(config, resolver) {
      this.config = config;
      this.resolver = resolver;
      this.picking = false;
      this.hovered = null;
      this.resolvePick = null;
      this.resolveEvent = null;
      // undefined = nothing queued; null = selection cleared.
      this.pendingUpdate = void 0;
      this.pendingAction = null;
      // Breadcrumb chain: elements from <body> down to the deepest element
      // visited on the current branch. The selection is always on this chain;
      // entries below it are drill-down memory for ArrowDown/crumb clicks.
      this.pathElements = [];
      // Latched by hideOverlay() during captures \u2014 refreshOverlay() honors it,
      // so scroll/resize events can't re-show the highlight mid-screenshot.
      this.overlayHidden = false;
      // Browser View page zoom (Electron setZoomFactor). Overlay chrome scales
      // inversely so outlines/fonts stay a constant screen size.
      this.pageZoom = 1;
      this.selectedElement = null;
      this.refreshOverlay = () => {
        const chipHeight = this.refreshChipChrome();
        this.styleBoxes();
        const selected = this.selectedElement?.isConnected ? this.selectedElement : null;
        const hovered = this.hovered?.isConnected && this.hovered !== selected ? this.hovered : null;
        if (this.overlayHidden || !selected && !hovered) {
          this.overlay.style.display = "none";
          this.hoverOverlay.style.display = "none";
          for (const el of this.allChips) el.style.display = "none";
          return;
        }
        if (!this.overlay.isConnected) {
          const host2 = document.body || document.documentElement;
          host2.appendChild(this.overlay);
          host2.appendChild(this.hoverOverlay);
          for (const el of this.allChips) host2.appendChild(el);
        }
        if (selected) {
          placeBox(this.overlay, selected.getBoundingClientRect());
          this.placeChips(
            this.selectedChip,
            this.selectedSizeChip,
            selected,
            chipHeight
          );
        } else {
          this.overlay.style.display = "none";
          hideChips(this.selectedChip, this.selectedSizeChip);
        }
        if (hovered) {
          placeBox(this.hoverOverlay, hovered.getBoundingClientRect());
          this.placeChips(this.hoverChip, this.hoverSizeChip, hovered, chipHeight);
        } else {
          this.hoverOverlay.style.display = "none";
          hideChips(this.hoverChip, this.hoverSizeChip);
        }
      };
      // Leaving the page (or BrowserView) does not emit a mousemove with a null
      // target \u2014 clear the hover highlight so it doesn't stay stale.
      this.onDocumentMouseLeave = () => {
        if (!this.hovered) return;
        this.hovered = null;
        this.refreshOverlay();
      };
      this.onKeyDown = (event) => {
        if (event.key === "Escape") {
          if (this.picking) {
            event.preventDefault();
            event.stopImmediatePropagation();
            this.finishPick(null);
          } else if (this.selectedElement) {
            event.preventDefault();
            event.stopImmediatePropagation();
            this.clearSelection();
          }
          return;
        }
        if (this.picking || !this.selectedElement || !this.selectedElement.isConnected) {
          return;
        }
        if (event.key === "Enter") {
          event.preventDefault();
          event.stopImmediatePropagation();
          if (event.metaKey || event.ctrlKey) {
            this.notifyScreenshot();
          } else {
            this.notifyImport();
          }
          return;
        }
        if (event.key !== "ArrowUp" && event.key !== "ArrowDown" && event.key !== "ArrowLeft" && event.key !== "ArrowRight") {
          return;
        }
        event.preventDefault();
        event.stopImmediatePropagation();
        if (event.key === "ArrowUp") {
          this.adjustSelection("up");
        } else if (event.key === "ArrowDown") {
          this.adjustSelection("down");
        } else if (event.key === "ArrowLeft") {
          this.adjustSelection("previous");
        } else {
          this.adjustSelection("next");
        }
      };
      document.querySelectorAll("[data-pencil-picker]").forEach((el) => {
        el.remove();
      });
      this.overlay = document.createElement("div");
      this.overlay.setAttribute("data-pencil-picker", "");
      this.overlay.style.cssText = "position:fixed;z-index:2147483647;pointer-events:none;display:none;box-sizing:border-box;";
      this.hoverOverlay = document.createElement("div");
      this.hoverOverlay.setAttribute("data-pencil-picker", "");
      this.hoverOverlay.style.cssText = this.overlay.style.cssText;
      this.cursorStyle = document.createElement("style");
      this.cursorStyle.setAttribute("data-pencil-picker", "");
      this.cursorStyle.textContent = "*, *::before, *::after { cursor: crosshair !important; }";
      this.selectedChip = this.createChip(true);
      this.selectedSizeChip = this.createChip(false);
      this.hoverChip = this.createChip(true);
      this.hoverSizeChip = this.createChip(false);
      this.allChips = [
        this.selectedChip,
        this.selectedSizeChip,
        this.hoverChip,
        this.hoverSizeChip
      ];
      this.pickHandlers = {
        mousemove: (event) => this.onMouseMove(event),
        click: (event) => this.onClick(event),
        mousedown: swallow,
        mouseup: swallow,
        pointerdown: swallow,
        pointerup: swallow
      };
      this.pickEvents = Object.keys(this.pickHandlers);
      window.addEventListener("keydown", this.onKeyDown, true);
      window.addEventListener("scroll", this.refreshOverlay, {
        capture: true,
        passive: true
      });
      window.addEventListener("resize", this.refreshOverlay);
    }
    pageZoomFactor() {
      return this.pageZoom > 0 ? this.pageZoom : 1;
    }
    zoomCssPx(cssPx) {
      return cssPx / this.pageZoomFactor();
    }
    zoomCss(cssPx) {
      return \`\${this.zoomCssPx(cssPx)}px\`;
    }
    createChip(ellipsis) {
      const el = document.createElement("div");
      el.setAttribute("data-pencil-picker", "");
      el.style.cssText = "position:fixed;z-index:2147483647;pointer-events:none;display:none;background:" + this.config.color + ";color:#ffffff;white-space:nowrap;" + (ellipsis ? "max-width:60vw;overflow:hidden;text-overflow:ellipsis;" : "");
      return el;
    }
    styleBoxes() {
      const color = this.config.color;
      const fill = this.config.fill;
      this.overlay.style.outline = \`\${this.zoomCss(1)} solid \${color}\`;
      this.overlay.style.outlineOffset = this.zoomCss(-1);
      this.overlay.style.background = fill;
      this.hoverOverlay.style.outline = \`\${this.zoomCss(2)} solid \${color}\`;
      this.hoverOverlay.style.outlineOffset = this.zoomCss(-2);
      this.hoverOverlay.style.background = fill;
    }
    styleChip(el) {
      el.style.font = this.zoomCss(12) + " Inter,-apple-system,BlinkMacSystemFont,system-ui,sans-serif";
      el.style.lineHeight = "1";
      el.style.padding = \`\${this.zoomCss(2)} \${this.zoomCss(4)}\`;
      el.style.borderRadius = this.zoomCss(4);
      el.style.boxShadow = "none";
    }
    refreshChipChrome() {
      for (const el of this.allChips) this.styleChip(el);
      return this.zoomCssPx(4) + this.zoomCssPx(12);
    }
    placeChips(descChip, sizeChipEl, element, chipHeight) {
      const rect = element.getBoundingClientRect();
      const gap = this.zoomCssPx(2);
      const chipTop = rect.top >= chipHeight + gap ? rect.top - chipHeight - gap : Math.max(0, rect.top) + gap;
      const chipLeft = Math.max(0, rect.left);
      const componentName = this.componentNameFor(element);
      const name = element.tagName.toLowerCase();
      descChip.textContent = componentName ? \`\${componentName} \\xB7 \${name}\` : name;
      descChip.style.display = "block";
      descChip.style.left = \`\${chipLeft}px\`;
      descChip.style.top = \`\${chipTop}px\`;
      sizeChipEl.style.display = "none";
    }
    /**
     * Keep the breadcrumb chain in sync with a selection move. Moves along the
     * existing chain (arrows, crumb clicks) preserve its deeper entries; moves
     * to an element off the chain rebuild it. Returns the selection's index.
     */
    updatePath(element) {
      const intact = this.pathElements.indexOf(element) !== -1 && this.pathElements.every(
        (el, i) => el.isConnected && (i === 0 || el.parentElement === this.pathElements[i - 1])
      );
      if (!intact) {
        this.pathElements = buildChain(element);
      }
      return this.pathElements.indexOf(element);
    }
    componentNameFor(element) {
      return this.resolver?.resolve(element) ?? null;
    }
    summarize(element) {
      const rect = element.getBoundingClientRect();
      const pathIndex = this.updatePath(element);
      const componentName = this.componentNameFor(element);
      const styles = summarizeStyles(element);
      const className = (element.getAttribute("class") || "").trim() || void 0;
      const componentNames = this.pathElements.map(
        (el) => this.componentNameFor(el)
      );
      for (let i = componentNames.length - 1; i > 0; i--) {
        if (componentNames[i] && componentNames[i] === componentNames[i - 1]) {
          componentNames[i] = null;
        }
      }
      const path = this.pathElements.map((el, i) => {
        const name = componentNames[i];
        return name ? { label: describe(el), componentName: name } : { label: describe(el) };
      });
      return {
        element: {
          tag: element.tagName.toLowerCase(),
          width: Math.round(rect.width),
          height: Math.round(rect.height),
          x: Math.round(rect.left),
          y: Math.round(rect.top),
          label: describe(element),
          selector: ensurePickSelector(element),
          ...componentName ? { componentName } : {},
          ...className ? { className } : {},
          ...styles ? { styles } : {}
        },
        path,
        pathIndex
      };
    }
    notifyUpdate(value) {
      this.deliverEvent({ type: "update", value });
    }
    notifyImport() {
      this.deliverEvent({ type: "import" });
    }
    notifyScreenshot() {
      this.deliverEvent({ type: "screenshot" });
    }
    deliverEvent(event) {
      const resolve2 = this.resolveEvent;
      if (resolve2) {
        this.resolveEvent = null;
        resolve2(event);
      } else if (event.type === "update") {
        this.pendingUpdate = event.value;
      } else if (event.type === "import" || event.type === "screenshot") {
        this.pendingAction = event.type;
      }
    }
    selectElement(element) {
      this.selectedElement = element;
      if (element.scrollIntoView) {
        element.scrollIntoView({ block: "nearest", inline: "nearest" });
      }
      this.refreshOverlay();
      this.notifyUpdate(this.summarize(element));
    }
    onMouseMove(event) {
      this.hovered = pickTarget(event);
      this.refreshOverlay();
    }
    onClick(event) {
      event.preventDefault();
      event.stopImmediatePropagation();
      const target = pickTarget(event);
      if (this.picking) {
        this.finishPick(target);
      } else if (target && target !== this.selectedElement) {
        this.selectElement(target);
      }
    }
    removePickListeners() {
      this.cursorStyle.remove();
      for (const type of this.pickEvents) {
        window.removeEventListener(type, this.pickHandlers[type], true);
      }
      document.documentElement.removeEventListener(
        "mouseleave",
        this.onDocumentMouseLeave,
        true
      );
    }
    finishPick(element) {
      this.picking = false;
      this.hovered = null;
      if (!element) {
        this.pathElements = [];
        this.removePickListeners();
      }
      this.selectedElement = element;
      this.refreshOverlay();
      const resolve2 = this.resolvePick;
      this.resolvePick = null;
      if (resolve2) resolve2(element ? this.summarize(element) : null);
    }
    clearSelection() {
      this.selectedElement = null;
      this.hovered = null;
      this.pathElements = [];
      this.removePickListeners();
      this.refreshOverlay();
      this.notifyUpdate(null);
    }
    adjustSelection(direction) {
      if (this.picking || !this.selectedElement || !this.selectedElement.isConnected) {
        return;
      }
      const index = this.updatePath(this.selectedElement);
      if (direction === "up") {
        const parent = this.selectedElement.parentElement;
        if (index > 0 && parent && parent !== document.documentElement) {
          this.selectElement(parent);
        }
      } else if (direction === "down") {
        const remembered = this.pathElements[index + 1];
        const next = remembered?.isConnected && remembered.parentElement === this.selectedElement ? remembered : selectableChild(this.selectedElement);
        if (next) this.selectElement(next);
      } else {
        const sibling = selectableSibling(
          this.selectedElement,
          direction === "next" ? 1 : -1
        );
        if (sibling) this.selectElement(sibling);
      }
    }
    dispose() {
      if (this.picking) this.finishPick(null);
      else if (this.selectedElement) this.clearSelection();
      window.removeEventListener("keydown", this.onKeyDown, true);
      window.removeEventListener("scroll", this.refreshOverlay, true);
      window.removeEventListener("resize", this.refreshOverlay);
      this.overlay.remove();
      this.hoverOverlay.remove();
      for (const el of this.allChips) el.remove();
      this.cursorStyle.remove();
    }
    get selected() {
      return this.selectedElement;
    }
    enable() {
      if (this.picking) this.finishPick(null);
      if (this.selectedElement) this.clearSelection();
      this.pendingUpdate = void 0;
      this.pendingAction = null;
      this.picking = true;
      (document.head || document.documentElement).appendChild(this.cursorStyle);
      for (const type of this.pickEvents) {
        window.addEventListener(type, this.pickHandlers[type], true);
      }
      document.documentElement.addEventListener(
        "mouseleave",
        this.onDocumentMouseLeave,
        true
      );
      this.refreshOverlay();
      return new Promise((resolve2) => {
        this.resolvePick = resolve2;
      });
    }
    cancel() {
      if (this.picking) this.finishPick(null);
      else if (this.selectedElement) this.clearSelection();
    }
    waitForEvent() {
      if (this.pendingAction) {
        const type = this.pendingAction;
        this.pendingAction = null;
        return Promise.resolve({ type });
      }
      if (this.pendingUpdate !== void 0) {
        const value = this.pendingUpdate;
        this.pendingUpdate = void 0;
        return Promise.resolve({ type: "update", value });
      }
      if (!this.selectedElement) {
        return Promise.resolve({ type: "update", value: null });
      }
      return new Promise((resolve2) => {
        this.resolveEvent = resolve2;
      });
    }
    selectPathEntry(index) {
      if (this.picking || !this.selectedElement) return;
      const target = this.pathElements[index];
      if (!target?.isConnected || target === this.selectedElement) return;
      this.selectElement(target);
    }
    selectBySelector(selector) {
      if (this.picking) return null;
      let target = null;
      try {
        target = document.querySelector(selector);
      } catch {
        return null;
      }
      if (!target || target.hasAttribute("data-pencil-picker")) {
        return null;
      }
      this.selectElement(target);
      return this.summarize(target);
    }
    hoverBySelector(selector) {
      let target = null;
      if (selector !== null) {
        try {
          target = document.querySelector(selector);
        } catch {
          target = null;
        }
      }
      this.hovered = target?.hasAttribute("data-pencil-picker") ? null : target;
      this.refreshOverlay();
    }
    getSelectedRect() {
      const element = this.selectedElement;
      if (!element?.isConnected) return null;
      const rect = element.getBoundingClientRect();
      return {
        x: rect.left + window.scrollX,
        y: rect.top + window.scrollY,
        width: rect.width,
        height: rect.height
      };
    }
    hideOverlay() {
      this.overlayHidden = true;
      this.overlay.style.display = "none";
      this.hoverOverlay.style.display = "none";
      for (const el of this.allChips) el.style.display = "none";
    }
    showOverlay() {
      this.overlayHidden = false;
      this.refreshOverlay();
    }
    setPageZoom(factor) {
      this.pageZoom = typeof factor === "number" && factor > 0 ? factor : 1;
      this.refreshOverlay();
    }
  };

  // src/dom-style-keys.ts
  var DOM_STYLE_KEYS = [
    "display",
    "flexDirection",
    "flexWrap",
    "gap",
    "justifyContent",
    "alignItems",
    "position",
    "zIndex",
    "flexGrow",
    "alignSelf",
    "gridTemplateColumns",
    "gridTemplateRows",
    "backgroundColor",
    "backgroundImage",
    "backgroundSize",
    "backgroundPosition",
    "backgroundRepeat",
    "backgroundClip",
    "webkitBackgroundClip",
    "borderTopWidth",
    "borderRightWidth",
    "borderBottomWidth",
    "borderLeftWidth",
    "borderTopColor",
    "borderRightColor",
    "borderBottomColor",
    "borderLeftColor",
    "borderTopStyle",
    "borderRightStyle",
    "borderBottomStyle",
    "borderLeftStyle",
    "borderTopLeftRadius",
    "borderTopRightRadius",
    "borderBottomRightRadius",
    "borderBottomLeftRadius",
    "outlineWidth",
    "outlineStyle",
    "outlineColor",
    "boxShadow",
    "opacity",
    "transform",
    // Individual transform properties. They apply before \`transform\` and never
    // show up in it, and Tailwind v4 emits them instead of a matrix
    // (\`scale-75\` \u2192 \`scale: 75%\`), so a capture that reads only \`transform\`
    // measures a transformed rect while calling the element untransformed.
    "translate",
    "rotate",
    "scale",
    "filter",
    "backdropFilter",
    "mixBlendMode",
    "color",
    "fontFamily",
    "fontSize",
    "fontWeight",
    "fontStyle",
    "letterSpacing",
    "lineHeight",
    "textAlign",
    "textIndent",
    "whiteSpace",
    "writingMode",
    "textOrientation",
    "textDecoration",
    "textTransform",
    "overflowX",
    "overflowY",
    "objectFit",
    "clipPath",
    "width",
    "height",
    "minWidth",
    "maxWidth",
    "paddingTop",
    "paddingRight",
    "paddingBottom",
    "paddingLeft",
    "marginTop",
    "marginRight",
    "marginBottom",
    "marginLeft"
  ];
  var DOM_TEXT_STYLE_KEYS = [
    "color",
    "fontFamily",
    "fontSize",
    "fontWeight",
    "fontStyle",
    "letterSpacing",
    "lineHeight",
    "textAlign",
    "whiteSpace",
    "writingMode",
    "textOrientation"
  ];
  var DOM_STYLE_KEY_CONFIG = {
    styleKeys: DOM_STYLE_KEYS,
    textStyleKeys: DOM_TEXT_STYLE_KEYS
  };

  // src/page-capture.ts
  async function decodeImage(options) {
    try {
      const array = bytesFromBase64(options.bytes);
      const blob = new Blob([array], { type: options.mime });
      const bitmap = await createImageBitmap(blob);
      const canvas = new OffscreenCanvas(bitmap.width, bitmap.height);
      const ctx = canvas.getContext("2d");
      if (!ctx) throw new Error("2d context unavailable");
      ctx.drawImage(bitmap, 0, 0);
      const encoded = await canvas.convertToBlob({ type: "image/png" });
      const out = new Uint8Array(await encoded.arrayBuffer());
      return {
        width: bitmap.width,
        height: bitmap.height,
        png: bytesToBase64(out)
      };
    } catch (error) {
      return { error: String(error) };
    }
  }
  var openImages = /* @__PURE__ */ new Map();
  var nextImageId = 1;
  function imageLoaded(image) {
    if (image.complete) {
      return Promise.resolve();
    }
    return new Promise((resolve2, reject) => {
      image.addEventListener("load", () => resolve2(), { once: true });
      image.addEventListener(
        "error",
        () => reject(new Error("The image failed to load.")),
        { once: true }
      );
    });
  }
  async function openImage(options) {
    const blob = new Blob([bytesFromBase64(options.bytes)], {
      type: options.mime
    });
    const url = URL.createObjectURL(blob);
    try {
      const image = new Image();
      image.src = url;
      await imageLoaded(image);
      const width = image.naturalWidth;
      const height = image.naturalHeight;
      if (!(width > 0) || !(height > 0)) {
        throw new Error("The image has no intrinsic size.");
      }
      const id = nextImageId++;
      openImages.set(id, { image, url });
      return { id, width, height };
    } catch (error) {
      URL.revokeObjectURL(url);
      return { error: String(error) };
    }
  }
  async function renderImageTile(options, targetDocument = document) {
    try {
      const entry = openImages.get(options.id);
      if (!entry) {
        throw new Error("The image handle is not open.");
      }
      const crop = options.crop;
      const width = Math.max(1, Math.round(crop.width));
      const height = Math.max(1, Math.round(crop.height));
      const canvas = targetDocument.createElement("canvas");
      canvas.width = width;
      canvas.height = height;
      const context = canvas.getContext("2d");
      if (!context) {
        throw new Error("Canvas 2D is unavailable.");
      }
      if (options.filter) {
        context.filter = options.filter;
      }
      context.drawImage(
        entry.image,
        crop.x,
        crop.y,
        crop.width,
        crop.height,
        0,
        0,
        width,
        height
      );
      const png = await new Promise((resolve2, reject) => {
        canvas.toBlob(
          (encoded) => encoded ? resolve2(encoded) : reject(new Error("PNG encoding failed.")),
          "image/png"
        );
      });
      return { png: bytesToBase64(new Uint8Array(await png.arrayBuffer())) };
    } catch (error) {
      return { error: String(error) };
    }
  }
  function closeImage(options) {
    const entry = openImages.get(options.id);
    if (entry) {
      openImages.delete(options.id);
      URL.revokeObjectURL(entry.url);
    }
  }
  function expandSvgUsesInMarkup(markup, sprites, baseUrl) {
    try {
      const spriteDocs = /* @__PURE__ */ new Map();
      for (const [url, text] of sprites) {
        try {
          const parsed = new DOMParser().parseFromString(text, "image/svg+xml");
          if (parsed.documentElement) spriteDocs.set(url, parsed);
        } catch {
        }
      }
      const doc = new DOMParser().parseFromString(markup, "image/svg+xml");
      const root = doc.documentElement;
      if (!root || String(root.nodeName).toLowerCase() !== "svg") return markup;
      const resolveTarget = (href) => {
        if (href.startsWith("#")) {
          return root.querySelector(href) || doc.getElementById(href.slice(1));
        }
        const hash = href.indexOf("#");
        if (hash < 0 || !baseUrl) return null;
        try {
          const url = new URL(href.slice(0, hash), baseUrl).href;
          const id = decodeURIComponent(href.slice(hash + 1));
          const sprite = spriteDocs.get(url);
          return sprite ? sprite.getElementById(id) : null;
        } catch {
          return null;
        }
      };
      const copyUseAttributes = (use, el) => {
        for (const attr of [...use.attributes]) {
          if (attr.name === "href" || attr.name.endsWith(":href")) continue;
          el.setAttribute(attr.name, attr.value);
        }
      };
      for (let pass = 0; pass < 8; pass++) {
        const uses = [...root.querySelectorAll("use")];
        if (uses.length === 0) break;
        let expanded = 0;
        for (const use of uses) {
          const href = use.getAttribute("href") || use.getAttributeNS("http://www.w3.org/1999/xlink", "href") || "";
          if (!href) continue;
          const target = resolveTarget(href);
          if (!target || target === use || target.contains(use)) continue;
          const tag = target.localName.toLowerCase();
          const viewBox = target.getAttribute("viewBox");
          if ((tag === "symbol" || tag === "svg") && viewBox) {
            const nested = doc.createElementNS(
              "http://www.w3.org/2000/svg",
              "svg"
            );
            nested.setAttribute("viewBox", viewBox);
            copyUseAttributes(use, nested);
            const aspect = target.getAttribute("preserveAspectRatio");
            if (aspect) nested.setAttribute("preserveAspectRatio", aspect);
            for (const child of target.childNodes) {
              nested.appendChild(child.cloneNode(true));
            }
            use.replaceWith(nested);
          } else if (tag === "g" || tag === "svg" || tag === "symbol" || tag === "a" || tag === "defs") {
            const group = doc.createElementNS("http://www.w3.org/2000/svg", "g");
            copyUseAttributes(use, group);
            for (const child of target.childNodes) {
              group.appendChild(child.cloneNode(true));
            }
            use.replaceWith(group);
          } else {
            const leaf = target.cloneNode(true);
            if (leaf instanceof Element) {
              leaf.removeAttribute("id");
              copyUseAttributes(use, leaf);
            }
            use.replaceWith(leaf);
          }
          expanded++;
        }
        if (expanded === 0) break;
      }
      for (const use of [...root.querySelectorAll("use")]) use.remove();
      if (!root.getAttribute("xmlns")) {
        root.setAttribute("xmlns", "http://www.w3.org/2000/svg");
      }
      return new XMLSerializer().serializeToString(root);
    } catch {
      return markup;
    }
  }

  // src/page-utils.ts
  function fontsReady() {
    return document.fonts.ready.then(() => true);
  }
  function waitForRepaint() {
    return new Promise((resolve2) => {
      requestAnimationFrame(() => requestAnimationFrame(() => resolve2()));
      setTimeout(resolve2, 500);
    });
  }
  function pageAllowsVerticalScrolling() {
    const root = document.scrollingElement || document.documentElement;
    if (!root) return true;
    const html = document.documentElement;
    const body = document.body;
    let overflowY = getComputedStyle(root).overflowY;
    if (root === html && overflowY === "visible" && body) {
      overflowY = getComputedStyle(body).overflowY;
    }
    return overflowY !== "hidden" && overflowY !== "clip";
  }
  function scrollPosition() {
    return { x: window.scrollX, y: window.scrollY };
  }
  function scrollPage(x, y) {
    window.scrollTo(x, y);
  }
  function settleScroll(x, y) {
    window.scrollTo(x, y);
    return new Promise((resolve2) => {
      requestAnimationFrame(resolve2);
      setTimeout(resolve2, 250);
    });
  }
  function pageDevicePixelRatio() {
    return window.devicePixelRatio;
  }
  function measureContentEdges() {
    const body = document.body;
    if (!body) return null;
    let left = Number.POSITIVE_INFINITY;
    let top = Number.POSITIVE_INFINITY;
    let right = Number.NEGATIVE_INFINITY;
    let bottom = Number.NEGATIVE_INFINITY;
    for (const el of body.children) {
      if (el.hasAttribute("data-pencil-picker")) continue;
      const rect = el.getBoundingClientRect();
      if (rect.width < 1 || rect.height < 1) continue;
      left = Math.min(left, rect.left);
      top = Math.min(top, rect.top);
      right = Math.max(right, rect.right);
      bottom = Math.max(bottom, rect.bottom);
    }
    if (right <= left || bottom <= top) {
      const rect = body.getBoundingClientRect();
      left = rect.left;
      top = rect.top;
      right = rect.right;
      bottom = rect.bottom;
    }
    const root = document.scrollingElement || document.documentElement;
    if (root.scrollWidth > root.clientWidth) {
      left = Math.min(left, -window.scrollX);
      right = Math.max(right, root.scrollWidth - window.scrollX);
    }
    if (root.scrollHeight > root.clientHeight) {
      top = Math.min(top, -window.scrollY);
      bottom = Math.max(bottom, root.scrollHeight - window.scrollY);
    }
    return {
      left: left + window.scrollX,
      top: top + window.scrollY,
      right: right + window.scrollX,
      bottom: bottom + window.scrollY
    };
  }

  // src/page-api.ts
  var PencilPageApi = class {
    constructor() {
      this.agent = new AgentOverlay();
    }
    resetPicker() {
      this.picker?.dispose();
      this.picker = new DomPicker(DOM_PICKER_CONFIG, new ComponentNameResolver());
      return this.picker;
    }
    crawl() {
      return crawlDom(
        DOM_STYLE_KEY_CONFIG,
        new ComponentNameResolver(),
        this.picker
      );
    }
    /** Reports a cleared selection when navigation left no picker session. */
    waitForPickerEvent() {
      return this.picker ? this.picker.waitForEvent() : Promise.resolve({ type: "update", value: null });
    }
    exportDom(kind) {
      return exportDomForAgent(
        { kind, styleKeys: DOM_STYLE_KEYS },
        new ComponentNameResolver(),
        this.picker?.selected ?? null
      );
    }
    fontsReady() {
      return fontsReady();
    }
    waitForRepaint() {
      return waitForRepaint();
    }
    preScrollPage(maxHeight) {
      return preScrollPage(maxHeight);
    }
    allowsVerticalScrolling() {
      return pageAllowsVerticalScrolling();
    }
    scrollPosition() {
      return scrollPosition();
    }
    scrollTo(x, y) {
      scrollPage(x, y);
    }
    settleScroll(x, y) {
      return settleScroll(x, y);
    }
    devicePixelRatio() {
      return pageDevicePixelRatio();
    }
    measureContentEdges() {
      return measureContentEdges();
    }
    decodeImage(options) {
      return decodeImage(options);
    }
    openImage(options) {
      return openImage(options);
    }
    renderImageTile(options) {
      return renderImageTile(options);
    }
    closeImage(options) {
      closeImage(options);
    }
    expandSvgUses(markup, sprites, baseUrl) {
      return expandSvgUsesInMarkup(markup, sprites, baseUrl);
    }
  };

  // src/page-api.entry.ts
  var pencilWindow = window;
  if (!pencilWindow.__pencil) {
    pencilWindow.__pencil = new PencilPageApi();
  }
})();
`,_e=e=>e.map(t=>JSON.stringify(t)??"null").join(", ");function V(e,...t){return`window.__pencil.${e}(${_e(t)})`}function mi(e,...t){return`window.__pencil && void window.__pencil.${e}(${_e(t)})`}function gi(e,...t){return`window.__pencil ? window.__pencil.${e}(${_e(t)}) : null`}function ln(e,...t){return`window.__pencil.picker.${e}(${_e(t)})`}function be(e,...t){return`window.__pencil && window.__pencil.picker && ${ln(e,...t)}`}function yi(e){return`window.__pencil ? window.__pencil.resetPicker().selectBySelector(${JSON.stringify(e)}) : null`}function wi(e){return`window.__pencil && void (window.__pencil.picker || window.__pencil.resetPicker()).hoverBySelector(${JSON.stringify(e)})`}var bi=15e3,vi=6;function Ot(e,t){try{let n=new URL(e,t);return n.protocol==="http:"||n.protocol==="https:"?n.href:void 0}catch{return}}function Xe(e){let t=new Map,n=new Map,r=0,i=0,o=(a,l,c=!1)=>{if(a.startsWith("data:"))return;let u=Ot(a,e.url);if(!u){i++;return}let h=t.get(u);h||(h={backgroundNodes:new Set,imageNodes:new Set,url:u},t.set(u,h)),c?h.backgroundNodes.add(l):h.imageNodes.add(l)},s=a=>{a.imageSrc&&o(a.imageSrc,a);let l=a.style.backgroundImage;if(l&&l!=="none")for(let c of jt(l)){if(c==="none"||c.includes("gradient("))continue;let u=c.includes("url(")?Yt(c):void 0;u&&o(u,a,!0)}for(let c of a.children)s(c)};s(e.root);for(let a of e.fontFaces??[]){let l=Ar(a.src);if(!l||ci(a.family)||l.url.startsWith("data:"))continue;let c=Ot(l.url,e.url);if(!c){r++;continue}n.has(c)||n.set(c,{cssFormat:l.format,url:c})}return{fonts:[...n.values()],images:[...t.values()],unsupportedFonts:r,unsupportedImages:i}}function Ve(e){try{return new URL(e).pathname.match(/\.([a-z0-9]+)$/i)?.[1].toLowerCase()}catch{return}}function Dt(e){let t=e==="jpeg"?"jpg":e;return t!==void 0&&We.has(t)?t:void 0}function xi(e){let t=Ve(e);return t!==void 0&&Kt.has(t)?t:void 0}function ki(e){if(e.length<4)return;let t=String.fromCharCode(...e.subarray(0,4));if(t==="wOF2")return"woff2";if(t==="wOFF")return"woff";if(t==="OTTO")return"otf";if(t==="true"||e[0]===0&&e[1]===1&&e[2]===0&&e[3]===0)return"ttf"}async function cn(e,t,n){let r=a=>({error:a,success:!1,url:e}),i;try{i=new URL(e)}catch{return r("Invalid URL.")}if(i.protocol!=="http:"&&i.protocol!=="https:")return r("Only HTTP(S) assets can be downloaded.");let o;try{o=await t(i.href,{redirect:"follow",signal:AbortSignal.timeout(bi)})}catch(a){return r(a instanceof Error?a.message:"Download failed.")}if(!o.ok)return r(`HTTP ${o.status}.`);if(Number(o.headers.get("content-length"))>n)return r("Asset is too large.");let s;try{s=await o.arrayBuffer()}catch(a){return r(a instanceof Error?a.message:"Could not read response.")}return s.byteLength>n?r("Asset is too large."):s.byteLength===0?r("Asset response is empty."):{bytes:new Uint8Array(s),contentType:o.headers.get("content-type")??"",href:i.href,success:!0}}async function Si(e,t,n){let r=await cn(e.url,t,n);if(!r.success)return r;let{bytes:i,contentType:o,href:s}=r,a=Dt(on(i)?.ext)||De(o)||Dt(Ve(s));return(!a||a==="png")&&He(i)&&(a="svg"),a?{fileContents:i.buffer,format:a,success:!0,url:e.url}:{error:"Response is not a supported image.",success:!1,url:e.url}}async function Ei(e,t,n){let r=await cn(e.url,t,n);if(!r.success)return r;let{bytes:i,contentType:o,href:s}=r,a=ki(i)??Gt(o)??xi(s)??Cr(e.cssFormat);return!a||o.toLowerCase().startsWith("text/html")?{error:"Response is not a supported font.",success:!1,url:e.url}:{fileContents:i.buffer,format:a,success:!0,url:e.url}}async function _i(e,t=fetch,n={}){let r=n.maxBytes??1/0,i=e.images,o=e.fonts,s={fonts:Array(o.length),images:Array(i.length)},a=[...i.map((u,h)=>({index:h,out:s.images,run:()=>Si(u,t,r)})),...o.map((u,h)=>({index:h,out:s.fonts,run:()=>Ei(u,t,r)}))],l=0,c=0;return await Promise.all(Array.from({length:Math.min(vi,a.length)},async()=>{for(;l<a.length;){let u=a[l++],h=await u.run(),y=h.success?h.fileContents.byteLength:0;h.success&&c+y>r?u.out[u.index]={error:"Combined browser import assets are too large.",success:!1,url:h.url}:(c+=y,u.out[u.index]=h)}})),s}async function Ci(e,t=fetch,n={}){let r=Xe(e),i=await _i({fonts:r.fonts.map(({cssFormat:o,url:s})=>({cssFormat:o,url:s})),images:r.images.map(({url:o})=>({url:o}))},t,n);return{fonts:r.fonts.map((o,s)=>({...o,...i.fonts[s]})),images:r.images.map((o,s)=>({...o,...i.images[s]})),unsupportedFonts:r.unsupportedFonts,unsupportedImages:r.unsupportedImages}}function un(e){return!!(e&&/tableValues\s*=\s*(['"])1(?:\s+|,)0\1/i.test(e)&&/feFunc[RGB]/i.test(e))}function Ti(e){let t=nn(e).filter(n=>tn.has(n.name)).map(n=>n.raw);return t.length>0?t.join(" "):un(e)?"invert(100%)":""}function hn(e){let t=nn(e).filter(n=>!tn.has(n.name)&&!(n.name==="url"&&un(n.raw))).map(n=>n.raw);return t.length>0?t.join(" "):"none"}function dn(e){let t=e.styleScale&&e.styleScale>0?e.styleScale:1;return{width:e.rect.w/t,height:e.rect.h/t}}function Oe(e,t,n){e.svgSource=t,n&&(e.imageSrc=n),e.style&&(e.style.backgroundImage="none"),n&&!e.children?.length&&e.isTextLeaf&&(delete e.text,delete e.isTextLeaf)}function ze(e,t){e.children?.length?e.style&&(e.style.backgroundImage=`url("${t}")`,e.style.backgroundSize="100% 100%",e.style.backgroundPosition="0% 0%",e.style.backgroundRepeat="no-repeat",delete e.svgSource):(e.imageSrc=t,delete e.svgSource,e.style&&(e.style.backgroundImage="none"),e.isTextLeaf&&(delete e.text,delete e.isTextLeaf))}function fn(e,t){let n=new Map;for(let r of e){let i=Jt(dn(r),r.style??{},t);if(!i)continue;let o=`${i.x},${i.y},${i.width},${i.height}`,s=n.get(o);s?s.nodes.push(r):n.set(o,{crop:i,nodes:[r]})}return[...n.values()]}function pn(e){let t=new Map;for(let n of e){let r=Ti(n.style?.filter)||"",i=t.get(r);i?i.push(n):t.set(r,[n])}return t}function Ai(e,t,n){let r=t.width>0?n.width/t.width:1,i=t.height>0?n.height/t.height:1;return{x:e.x*r,y:e.y*i,width:e.width*r,height:e.height*i}}var Ii="image/svg+xml";async function Bi(e,t,n,r){let i=new TextDecoder().decode(t),o=[],s=new Set,a=[...e.backgroundNodes].filter(h=>!h.imageSrc&&(!h.svgSource||h.svgSource===i)),l,c=!1,u=async()=>(c||(c=!0,l=await n(t,Ii)),l);try{let h;if(a.length>0&&(h=Wr(i)??(await u())?.intrinsic),h)for(let y of fn(a,h)){let g=Pt(i,y.crop);for(let[f,p]of pn(y.nodes)){let m=await u(),S=m?await m.rasterizeTile(Ai(y.crop,h,m.intrinsic),f||void 0):void 0,b;S&&(b=r(),o.push({bytes:S,key:b}));for(let v of p)f?b?(ze(v,b),v.style&&(v.style.filter=hn(v.style.filter)),s.add(v)):g&&(Oe(v,g),s.add(v)):g?(Oe(v,g,b),s.add(v)):b&&(ze(v,b),s.add(v))}}for(let y of e.imageNodes)y.svgSource=i;for(let y of e.backgroundNodes)if(!(s.has(y)||y.imageSrc||y.children?.length)){if(h){let g=Jt(dn(y),y.style??{},h),f=g?Pt(i,g):void 0;if(f){Oe(y,f);continue}}y.svgSource=i}}finally{l?.destroy()}return o}async function Ri(e,t,n,r,i){let o=[],s=new Set,a=[...e.backgroundNodes].filter(l=>!l.imageSrc&&!l.svgSource);if(a.length>0){let l=await r(t,n);if(l)try{let c=l.intrinsic;for(let u of fn(a,c))for(let[h,y]of pn(u.nodes)){let g=await l.rasterizeTile(u.crop,h||void 0);if(!g)continue;let f=i();o.push({bytes:g,key:f});for(let p of y)ze(p,f),h&&p.style&&(p.style.filter=hn(p.style.filter)),s.add(p)}Fi([...e.backgroundNodes],s,c)}finally{l.destroy()}}return{needsFullAsset:e.imageNodes.size>0||[...e.backgroundNodes].some(l=>!s.has(l)),tiles:o}}function Fi(e,t,n){if(!(!(n.width>0)||!(n.height>0)))for(let r of e){if(t.has(r)||!r.style||r.imageSrc||r.svgSource||Mr(r.style).backgroundRepeat?.toLowerCase()!=="no-repeat")continue;let i=(r.style.backgroundSize??"auto").trim().toLowerCase();(i===""||i==="auto"||i==="auto auto")&&(r.style.backgroundSize=`${n.width}px ${n.height}px`)}}var Ui=/<use\b[^>]*\b(?:xlink:)?href\s*=\s*["']([^"']+)["']/gi,Li=/(?:xlink:)?href\s*=\s*["'][^"'#\s]+#/i;function mn(e){return/<use\b/i.test(e)}function Ni(e,t){if(!t)return[];let n=new Set;for(let[,r]of e.matchAll(Ui)){let i=r.indexOf("#");if(!(i<=0||r.startsWith("data:")))try{n.add(new URL(r.slice(0,i),t).href)}catch{}}return[...n]}async function Pi(e,t,n){let r=[];return await Promise.all(Ni(e,t).map(async i=>{try{let o=await n(i);o&&r.push([i,o])}catch{}})),r}async function Mi(e,t,n=6){let r=[];se(e.root,o=>{o.svgSource&&mn(o.svgSource)&&Li.test(o.svgSource)&&r.push(o)});let i=0;await Promise.all(Array.from({length:Math.min(n,r.length)},async()=>{for(;i<r.length;){let o=r[i++];o.svgSource&&=await t(o.svgSource)}}))}async function Oi(e,t){let n=e.debugger,r=!n.isAttached();r&&n.attach("1.3");try{return await t()}finally{r&&n.detach()}}async function ve(e){await e.mainFrame.executeJavaScript("!!window.__pencil",!0).catch(()=>!1)||await e.mainFrame.executeJavaScript(pi,!0)}async function Di(e){await e.mainFrame.executeJavaScript(V("waitForRepaint"),!0).catch(()=>{})}async function $i(e){let t=await e.mainFrame.executeJavaScript(V("devicePixelRatio"),!0).catch(()=>{});return Math.floor(16384/(t&&t>0?t:2))}async function zi(e,t,n={format:"png"}){let r=e.getZoomFactor(),{data:i}=await e.debugger.sendCommand("Page.captureScreenshot",{...n,optimizeForSpeed:!0,captureBeyondViewport:!0,clip:{x:t.x*r,y:t.y*r,width:t.width*r,height:t.height*r,scale:1/r}});return N.Buffer.from(Se(i))}function ke(e){return e.buffer.slice(e.byteOffset,e.byteOffset+e.byteLength)}var Ge=15e3;async function ji(e,t=6){let n=0;await Promise.all(Array.from({length:Math.min(t,e.length)},async()=>{for(;n<e.length;)await e[n++]()}))}function gn(e,t){return/^[a-z]+:\/\//i.test(e)?e:new URL(e,t).href}async function Wi(e,t,n,r){let i=ui(e);if(i)try{let o=await n.session.fetch(i,{signal:AbortSignal.timeout(Ge),referrer:t});return o.ok?(await o.json()).thumbnail_url:void 0}catch(o){r.warn(`Browser View embed thumbnail fetch failed: ${o}`);return}}async function qi(e,t){let n=await t.session.fetch(e,{signal:AbortSignal.timeout(Ge)});if(!n.ok)return;let r=N.Buffer.from(await n.arrayBuffer());if(r.length!==0)return{bytes:r,response:n}}async function yn(e,t,n){if(e.startsWith("data:"))return Xt(e);let r=await n.session.fetch(gn(e,t),{signal:AbortSignal.timeout(Ge)});if(r.ok)return await r.text()}async function Yi(e,t,n,r){let i,o;if(e.startsWith("data:")){let c=Ht(e);if(!c)return;i=N.Buffer.from(c.bytes),o=De(c.mime)||"png"}else{let c=gn(e,t),u=await qi(c,n);if(!u)return;i=u.bytes,o=De(u.response.headers.get("content-type")??"")||Ve(c)||""}let s=on(i),a=s?.ext??o;if((!a||a==="png")&&He(i)&&(a="svg"),a||="png",a==="jpeg"&&(a="jpg"),Zt.has(a))return{bytes:i,ext:a};let l=await wn(i,s?.mime??`image/${a}`,n,r);return l?{bytes:l.png,ext:"png"}:(r.warn(`Browser View could not convert ${a} image to PNG for ${e}`),{bytes:i,ext:a})}function Hi(e){if(Vt(e))return!0;try{let t=new URL(e);if(t.pathname.toLowerCase().endsWith("/load.php"))return t.searchParams.has("image")}catch{}return/(?:\?|&)image=/i.test(e)}async function wn(e,t,n,r){if(!n.isDestroyed())try{let i=await n.mainFrame.executeJavaScript(V("decodeImage",{bytes:Ee(e),mime:t}),!0);if("error"in i){r.warn(`Browser View image decode failed: ${i.error}`);return}return!i.png||!(i.width>0)||!(i.height>0)?void 0:{width:i.width,height:i.height,png:N.Buffer.from(Se(i.png))}}catch(i){r.warn(`Browser View image decode failed: ${i}`);return}}async function bn(e,t,n,r){if(t.isDestroyed()||!mn(e))return e;let i=await Pi(e,r,async o=>{try{return await yn(o,r??"",t)}catch(s){n.warn(`Browser View SVG sprite fetch failed for ${o}: ${s}`);return}});try{let o=await t.mainFrame.executeJavaScript(V("expandSvgUses",e,i,r??""),!0);return typeof o=="string"&&o.length>0?o:e}catch(o){return n.warn(`Browser View SVG <use> expand failed: ${o}`),e}}function Xi(e){let t=e.toLowerCase()==="jpeg"?"jpg":e.toLowerCase();return We.has(t)?qe(t):`image/${t}`}async function Vi(e,t,n){t.isDestroyed()||await Mi(e,r=>bn(r,t,n,e.url))}async function Gi(e,t,n){await fi(e,async r=>{try{if(Hi(r))return await yn(r,e.url,t);let i=await Yi(r,e.url,t,n);if(i&&(i.ext==="svg"||He(i.bytes)))return i.bytes.toString("utf8")}catch(i){n.warn(`Browser View mask fetch failed for ${r}: ${i}`)}})}async function Ki(e,t,n){await hi(e,r=>Wi(r,e.url,t,n))}async function Zi(e,t,n,r,i){let o=[];se(e.root,s=>{s.captureRect&&!s.imageSrc&&o.push(s)}),o.length!==0&&await Oi(t,async()=>{let s=await n.maxCaptureCssSize(),a=0;for(let l of o){let c=l.captureRect;if(a++,!c||c.w<1||c.h<1){i?.(a,o.length);continue}try{l.imageSrc=`data:image/jpeg;base64,${Ee(await n.captureRegion({x:c.x,y:c.y,width:Math.min(Math.ceil(c.w),s),height:Math.min(Math.ceil(c.h),s)},{format:"jpeg",quality:90}))}`}catch(u){r.warn(`Browser View element screenshot failed: ${u}`)}i?.(a,o.length)}})}async function Ji(e,t,n,r){di(e);let i=[],o=[],s=0,a=()=>`sprite:${s++}.png`,l=Qi(t,n),c=Xe(e),u=c.fonts.length+c.images.length,h=0,y=await Ci(e,async(g,f)=>{try{return await t.session.fetch(g instanceof URL?g.href:g,f)}finally{h++,r?.(h,u)}});for(let g of y.fonts){if(!g.success){n.warn(`Browser View font download failed for ${g.url}: ${g.error}`);continue}i.push(g)}return await ji(y.images.map(g=>async()=>{if(!g.success){n.warn(`Browser View image download failed for ${g.url}: ${g.error}`);return}let f=N.Buffer.from(new Uint8Array(g.fileContents)),p=g.format;if(!Zt.has(p)){let v=await wn(f,qe(g.format),t,n);v?(f=v.png,p="png"):n.warn(`Browser View could not convert ${p} image to PNG for ${g.url}`)}let m=v=>{for(let ee of v)o.push({fileContents:ee.bytes,format:"png",success:!0,url:ee.key})};if(p==="svg"){let v=await bn(f.toString("utf8"),t,n,e.url);m(await Bi(g,ke(N.Buffer.from(v,"utf8")),l,a));return}let{needsFullAsset:S,tiles:b}=await Ri(g,ke(f),Xi(p),l,a);m(b),S&&o.push({fileContents:ke(f),format:p,success:!0,url:g.url})})),(y.unsupportedImages>0||y.unsupportedFonts>0)&&n.warn(`Browser View skipped ${y.unsupportedImages} image and ${y.unsupportedFonts} font asset URLs that could not be resolved.`),{fonts:i,images:o}}function Qi(e,t){return async(n,r)=>{if(e.isDestroyed())return;let i;try{i=await e.mainFrame.executeJavaScript(V("openImage",{bytes:Ee(new Uint8Array(n)),mime:r}),!0)}catch(l){t.warn(`Browser View atlas decode failed: ${l}`);return}if("error"in i){t.warn(`Browser View atlas decode failed: ${i.error}`);return}let{id:o,width:s,height:a}=i;return{intrinsic:{width:s,height:a},rasterizeTile:async(l,c)=>{if(!e.isDestroyed())try{let u=await e.mainFrame.executeJavaScript(V("renderImageTile",{id:o,crop:l,filter:c}),!0);if("error"in u){t.warn(`Browser View tile render failed: ${u.error}`);return}return ke(N.Buffer.from(Se(u.png)))}catch(u){t.warn(`Browser View tile render failed: ${u}`);return}},destroy:()=>{e.isDestroyed()||e.mainFrame.executeJavaScript(V("closeImage",{id:o}),!0).catch(()=>{})}}}}var eo=class extends je.EventEmitter{log;screenshots;session;pendingRepaint=!1;busy=!1;constructor(e,t={}){super(),this.webContents=e,this.log={warn:t.onWarning??(n=>ri.warn(n))},this.screenshots=t.screenshots??!1}get picker(){return this.session?{pick:this.session.pick}:void 0}startPicking(e={}){if(this.session)return;let t={pick:void 0};this.session=t,this.notifyState(),this.runPicker(t,e.pageZoom)}async endPicking(){this.session&&(this.session=void 0,this.notifyState(),!this.webContents.isDestroyed()&&(await this.webContents.mainFrame.executeJavaScript(be("cancel"),!0).catch(()=>{}),this.pendingRepaint=!0))}async select(e){await ve(this.webContents).catch(()=>{});let t=await this.webContents.mainFrame.executeJavaScript(yi(e),!0).catch(()=>null);if(!t)return;let n={pick:t};return this.session=n,this.notifyState(),this.watch(n),t}async hover(e){await ve(this.webContents).catch(()=>{}),await this.webContents.mainFrame.executeJavaScript(wi(e??null),!0).catch(()=>{})}async selectPathEntry(e){await this.webContents.mainFrame.executeJavaScript(be("selectPathEntry",e),!0).catch(()=>{})}async setPickerZoom(e){this.session&&await this.webContents.mainFrame.executeJavaScript(be("setPageZoom",e),!0).catch(()=>{})}async settlePickerTeardown(){this.pendingRepaint&&(this.pendingRepaint=!1,await Di(this.webContents))}async capture(e={}){if(this.busy)throw Error("A capture is already running.");this.busy=!0;try{let t=this.webContents;await this.settlePickerTeardown(),await ve(t);let n=await t.mainFrame.executeJavaScript(V("crawl"),!0);await Gi(n,t,this.log),await Vi(n,t,this.log),await Ki(n,t,this.log);let r=Xe(n),i=0,o=0,s=0,a=r.fonts.length+r.images.length,l=()=>e.onProgress?.(Math.min(1,(i+s)/(o+a+1)));l(),this.screenshots&&await Zi(n,t,{maxCaptureCssSize:()=>$i(t),captureRegion:(u,h)=>zi(t,u,h)},this.log,(u,h)=>{i=u,o=h,l()});let c=await Ji(n,t,this.log,(u,h)=>{s=u,a=h,l()});return e.onProgress?.(1),{snapshot:n,assets:c,serialize:()=>Nr(n,c)}}finally{this.busy=!1}}dispose(){let e=this.session;this.session=void 0,this.pendingRepaint=!1,e&&this.notifyState(),this.removeAllListeners()}notifyState(){this.emit("picker",this.picker)}endSession(e){this.session===e&&(this.session=void 0,this.notifyState())}async runPicker(e,t){let n=this.webContents;n.focus();let r;try{await ve(n),await n.mainFrame.executeJavaScript(mi("resetPicker"),!0),t!==void 0&&await n.mainFrame.executeJavaScript(be("setPageZoom",t),!0),r=await n.mainFrame.executeJavaScript(ln("enable"),!0)}catch(i){this.log.warn(`Browser node picker failed to start: ${i}`),this.endSession(e);return}if(this.session===e){if(e.pick=r??void 0,!r){this.endSession(e);return}this.notifyState(),await this.watch(e)}}async watch(e){let t=this.webContents;try{for(;;){let n=await t.mainFrame.executeJavaScript(gi("waitForPickerEvent"),!0)??{type:"update",value:null};if(this.session!==e)return;if(n.type==="import"||n.type==="screenshot"){this.emit("action",n.type);continue}if(!n.value)break;e.pick=n.value,this.notifyState()}}catch(n){this.log.warn(`Browser node picker watch failed: ${n}`)}this.endSession(e)}},vn=class extends je.EventEmitter{capturer;constructor(e,t={}){super(),this.capturer=new eo(e,t),this.capturer.on("picker",n=>{this.emit("picker",n)}),this.capturer.on("action",n=>{this.emit("action",n)})}get picker(){return this.capturer.picker}startPicking(e){this.capturer.startPicking(e)}endPicking(){return this.capturer.endPicking()}select(e){return this.capturer.select(e)}hover(e){return this.capturer.hover(e)}selectPathEntry(e){return this.capturer.selectPathEntry(e)}setPickerZoom(e){return this.capturer.setPickerZoom(e)}async capture(e){return(await this.capturer.capture(e)).serialize()}dispose(){this.capturer.dispose()}};var xn="__hermesPenCapture";function to(){let e=[],t=new Map,n=[],r=1,i=!1,o=0,s="",a=!1,l=null;function c(p){let m=r++;return new Promise((S,b)=>{t.set(m,{reject:b,resolve:S}),e.push({...p,id:m})})}function u(p){let m=atob(p),S=new Uint8Array(m.length);for(let b=0;b<m.length;b++)S[b]=m.charCodeAt(b);return S}async function h(p){if(!i)try{return await(0,eval)(p)}catch(m){if(!(m instanceof EvalError))throw m;i=!0}return c({code:p,kind:"eval"})}async function y(p,m){let S=p instanceof URL?p.href:String(p);if(/^(data|blob):/i.test(S))return fetch(S);let b=await c({kind:"fetch",method:m?.method||"GET",url:S}),v=b.status===204||b.status===304||b.status<200;return new Response(v?null:new Blob([u(b.base64)]),{headers:b.headers,status:b.status>=200&&b.status<=599?b.status:502})}let g={debugger:{attach:()=>{},detach:()=>{},isAttached:()=>!0,sendCommand:(p,m)=>c({kind:"cdp",method:p,params:m??{}})},focus:()=>{},getZoomFactor:()=>1,isDestroyed:()=>!1,mainFrame:{executeJavaScript:h},session:{fetch:y}},f={dispose(){for(let p of t.values())p.reject(new Error("capture cancelled"));t.clear(),s="",e.length=0,n.length=0,delete window[xn]},fail(p,m){t.get(p)?.reject(new Error(m)),t.delete(p)},poll(){return{done:a,error:l,progress:o,requests:e.splice(0),size:s.length,warnings:n.splice(0)}},read(p,m){return s.slice(p,p+m)},settle(p,m){t.get(p)?.resolve(m),t.delete(p)},start(p={}){let m=new vn(g,{onWarning:b=>{n.push(String(b))},screenshots:p.screenshots!==!1});return(async()=>{if(p.selector&&!await m.select(p.selector))throw new Error(`nothing on the page matches '${p.selector}'`);return m.capture({onProgress:b=>{o=b}})})().then(b=>{s=b,a=!0},b=>{l=b instanceof Error?b.message:String(b),a=!0}),!0}};window[xn]=f}to();})();
