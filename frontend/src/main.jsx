import React from "react";
import { createRoot } from "react-dom/client";
import "@radix-ui/themes/styles.css";
import "./styles.css";
import SignedInApp from "./SignIn.jsx";

createRoot(document.getElementById("root")).render(
  <React.StrictMode>
    <SignedInApp />
  </React.StrictMode>
);
