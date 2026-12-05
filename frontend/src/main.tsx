import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router";
import { Product } from "./app/Product";
import "./opsledger.css";

createRoot(document.getElementById("root")!).render(<BrowserRouter><Product /></BrowserRouter>);
